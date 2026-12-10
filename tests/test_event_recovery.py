"""Приёмка восстановления доставки оценок после остановки брокера."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import allure
import pytest

from src import asserts, generate, report
from src.configuration import config
from src.http_error import HttpError

_gateway = urlsplit(config.BASE_URL)
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.progress,
    pytest.mark.skipif(
        os.getenv("OVM_EVENT_RECOVERY_E2E") != "1"
        or os.getenv("OVM_E2E_ISOLATED_STACK") != "1"
        or _gateway.scheme != "http"
        or _gateway.hostname not in {"127.0.0.1", "localhost", "api-gateway"},
        reason="Требуется одноразовый стенд с Kafka и Rating",
    ),
]


def _wait_for_control(evidence: Path, phase: str, timeout: int) -> None:
    failed = evidence / "broker-recovery.failed"
    asserts.wait(
        lambda: (evidence / f"broker-{phase}").is_file() or failed.is_file(),
        timeout=timeout, interval=0.2, message=f"Стенд подтвердил фазу {phase}",
    )
    if failed.is_file():
        pytest.fail("Контроллер не завершил проверку Kafka")


@allure.title("Оценка сохраняется, а баллы после сбоя Kafka начисляются один раз")
def test_grade_survives_broker_restart_and_replay(api, admin, regular_user, scenario_data):
    evidence = Path(os.environ["OVM_EVENT_RECOVERY_DIR"])
    if not evidence.is_dir() or any(evidence.glob("broker-*")):
        pytest.fail("Для проверки нужен новый каталог обмена с контроллером стенда")

    with report.step("Автор публикует тест. У студента нет начислений"):
        topic_id = scenario_data.topic(admin, "Доставка оценок")
        task = scenario_data.task(
            admin, title="Выберите чётное число", statement="Какое число чётное?",
            options=[("4", True), ("5", False)], topic_id=topic_id, estimated_minutes=2,
        )
        api.change_task_status(admin, task.id, "published")
        right = next(option for option in task.options if option.isCorrect)
        wrong = next(option for option in task.options if not option.isCorrect)
        asserts.equal(api.rating.balance(regular_user).total, 0, "История начинается с нуля")

    with report.step("Студент получает вердикт и повторяет запрос при остановленном брокере"):
        (evidence / "broker-stop.request").touch(exist_ok=False)
        _wait_for_control(evidence, "stopped", 45)
        earlier = api.submit_answer(regular_user, task.id, task.taskVersionId, [wrong.id])
        key = generate.uuid4()
        accepted = api.submit_answer(regular_user, task.id, task.taskVersionId, [right.id], idempotency_key=key)
        repeated = api.submit_answer(regular_user, task.id, task.taskVersionId, [right.id], idempotency_key=key)
        asserts.equal(earlier.verdict, "wrong_answer", "Ранний результат сохранён")
        asserts.equal(accepted.verdict, "accepted", "Сервис задач вернул итоговый вердикт")
        asserts.equal(repeated.id, accepted.id, "Повтор запроса вернул ту же запись")
        asserts.equal(api.get_submission(regular_user, accepted.id).verdict, "accepted", "Итог уже доступен студенту")
        (evidence / "broker-probe.confirmed").touch(exist_ok=False)

    with report.step("Брокер запускается и доставляет оставшиеся в очереди оценки"):
        _wait_for_control(evidence, "ready", 85)
        def credited():
            try:
                return api.rating.balance(regular_user).learning == 10
            except HttpError as error:
                if error.response == {"errors": [{"extensions": {"code": "SERVICE_UNAVAILABLE"}}]}:
                    return False
                raise

        asserts.wait(credited, timeout=75, message="После восстановления студент получил десять баллов")
        history_before = api.rating.history(regular_user).entries
        asserts.equal([(row.reason, row.points) for row in history_before], [("first_solve", 10)], "Одно начисление")

    with report.step("Контроллер повторяет исходные сообщения в обратном порядке"):
        request = {"accepted": accepted.id, "earlier": earlier.id}
        pending = evidence / "replay-request.tmp"
        pending.write_text(json.dumps(request), encoding="utf-8")
        pending.rename(evidence / "broker-replay.request")
        _wait_for_control(evidence, "replayed", 60)
        verifies = json.loads((evidence / "broker-replayed").read_text(encoding="utf-8"))
        asserts.equal(verifies, {"accepted_outcomes": 1, "earlier_outcomes": 1}, "Каждая оценка осталась единственной")
        asserts.equal(api.rating.history(regular_user).entries, history_before, "В рейтинге осталась одна проводка")
        asserts.equal(api.rating.balance(regular_user).learning, 10, "Баланс не изменился после replay")
        actual = {row["id"]: row["verdict"] for row in api.my_submissions(regular_user, task.id)}
        asserts.equal(actual, {earlier.id: "wrong_answer", accepted.id: "accepted"}, "Оба вердикта сохранены")
