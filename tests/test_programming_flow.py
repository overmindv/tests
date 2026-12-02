from __future__ import annotations

import json
import os
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from random import Random
from time import perf_counter_ns

import pytest

from src import asserts, generate, report
from src.api.gateway import AuthContext, Gateway, ITCodeSubmission, ProgrammingLanguage, Task
from src.api.graphql_client import GraphQLClient
from src.api.suite_fixture import PUBLIC_INPUT, create_programming_draft, publish_suite, verify_reference
from src.http_error import HttpError

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.tasks,
    pytest.mark.skipif(os.environ.get("GRADED_E2E") != "1", reason="Requires the dedicated graded Compose stack"),
]

PROGRAMS = {
    "python": {
        "filename": "main.py",
        "echo": "import sys\nsys.stdout.write(sys.stdin.read())\n",
        "sample": "print('sample-line')\n",
        "overflow": "print('x' * 4096)\n",
        "wait": "import time\ntime.sleep(3)\n",
    },
    "go": {
        "filename": "main.go",
        "echo": 'package main\nimport ("io"; "os")\nfunc main() { io.Copy(os.Stdout, os.Stdin) }\n',
        "sample": 'package main\nimport "fmt"\nfunc main() { fmt.Println("sample-line") }\n',
        "overflow": 'package main\nimport ("fmt"; "strings")\nfunc main() { fmt.Println(strings.Repeat("x", 4096)) }\n',
        "wait": 'package main\nimport "time"\nfunc main() { time.Sleep(3*time.Second) }\n',
    },
}
SQL_JOIN = "SELECT courses.title FROM courses JOIN lessons USING (course_id);"
SQL_DISTINCT = "SELECT DISTINCT courses.title FROM courses JOIN lessons USING (course_id);"

CAPACITY_ACCOUNTS = 50
CAPACITY_READERS = 10


@pytest.fixture
def publish_programming_task(api, admin, scenario_data, request):
    def publish(title, statement, language, cases, reference):
        topic_id = scenario_data.topic(admin, "Практика программирования")
        task_id = create_programming_draft(admin, topic_id, title, statement, cases)
        request.addfinalizer(lambda: asserts.equal(api.delete_task(admin, task_id), True, "Тестовая задача удалена"))
        draft = api.admin_it_task(admin, task_id)
        version_id = publish_suite(admin, draft, language, cases)
        current = api.admin_it_task(admin, task_id)
        asserts.equal(current.taskVersionId, version_id, "Задача ссылается на опубликованный набор")
        verify_reference(admin, current, language, reference)
        publication = api.change_task_status(admin, task_id, "published")
        asserts.equal(publication["status"], "published", "Задача опубликована")
        return api.admin_it_task(admin, task_id)

    return publish


def _sqlite_case(title: str, lesson_count: int, *, hidden: bool) -> dict:
    fixture = {
        "ordered": False,
        "tables": [
            {
                "name": "courses",
                "columns": [{"name": "course_id", "type": "INTEGER"}, {"name": "title", "type": "TEXT"}],
                "rows": [[1, title], [2, "No lessons"]],
            },
            {
                "name": "lessons",
                "columns": [{"name": "course_id", "type": "INTEGER"}],
                "rows": [[1] for _ in range(lesson_count)],
            },
        ],
    }
    return {
        "id": "suite-private" if hidden else "suite-sample",
        "input": json.dumps(fixture),
        "output": json.dumps([[title] for _ in range(lesson_count)]),
        "hidden": hidden,
    }


def _completed(api, actor, submission_id):
    current = api.get_code_submission(actor, submission_id, include_run_mode=True)
    return current if current.status == "completed" else None


def _wait(api, actor, submitted):
    return asserts.wait(
        lambda: _completed(api, actor, submitted.id),
        timeout=120,
        interval=2,
        message="Посылка завершилась в настоящем Sandbox",
    )


def _check_private(submission: ITCodeSubmission, hidden: str) -> None:
    asserts.equal(submission.runMode, "graded", "Результат относится к закрытой проверке")
    asserts.equal(len(submission.tests), 0, "API не показывает отдельные кейсы закрытой проверки")
    dump = submission.model_dump_json()
    asserts.is_false(hidden in dump or "suite-private" in dump, "Ответ не содержит скрытый ввод или его ID")
    for phase in (submission.compilation, submission.execution):
        if phase is not None:
            asserts.equal(bool(phase.stdout or phase.stderr), False, "Подробный вывод фазы не опубликован")


def _capacity_reads(actors: list[AuthContext]) -> list[float]:
    client = GraphQLClient(timeout=5)
    client.session.trust_env = False
    api = Gateway(client)
    elapsed = []
    with client.session:
        for actor in actors:
            start = perf_counter_ns()
            if api.current_user_id(actor) != actor.user_id:
                raise AssertionError("Профиль не принадлежит тестовому аккаунту")
            elapsed.append((perf_counter_ns() - start) / 1e6)
    return elapsed


def _capacity_grade(actor: AuthContext, task: Task, language: ProgrammingLanguage) -> float:
    client = GraphQLClient(timeout=5)
    client.session.trust_env = False
    api = Gateway(client)
    with client.session:
        start = perf_counter_ns()
        submitted = api.submit_source(actor, task, PROGRAMS[language]["echo"], language=language, run_mode="graded")
        result = _wait(api, actor, submitted)
        if result.verdict != "accepted" or result.runMode != "graded" or result.tests:
            raise AssertionError("Контрольная посылка не прошла закрытую проверку")
        return (perf_counter_ns() - start) / 1e6


def _isolated_evidence() -> Path:
    evidence = Path("/evidence")
    if os.getenv("BASE_URL") != "http://api-gateway:8081" or not evidence.is_dir():
        raise RuntimeError("This scenario requires the graded Compose stack")
    return evidence


def _publish_echo_task(publish_programming_task, title: str, language: ProgrammingLanguage) -> Task:
    hidden = f"fixture-private-suite-{generate.uuid4()}\n"
    return publish_programming_task(
        title, "Повторите входную строку.", language,
        [
            {"id": "suite-sample", "input": PUBLIC_INPUT, "output": PUBLIC_INPUT, "hidden": False},
            {"id": "suite-private", "input": hidden, "output": hidden, "hidden": True},
        ],
        PROGRAMS[language]["echo"],
    )


@pytest.mark.skipif(os.getenv("GRADED_CAPACITY") != "1", reason="Use run_graded_e2e.py --capacity")
@pytest.mark.timeout(360)
def test_bounded_capacity(scenario_data, publish_programming_task):
    evidence = _isolated_evidence()
    actors = [scenario_data.user() for _ in range(CAPACITY_ACCOUNTS)]
    languages: tuple[ProgrammingLanguage, ...] = ("python", "go")
    tasks = [_publish_echo_task(publish_programming_task, f"Capacity {language}", language) for language in languages]

    start = perf_counter_ns()
    with ThreadPoolExecutor(max_workers=CAPACITY_READERS + len(languages)) as pool:
        jobs = {
            language: pool.submit(_capacity_grade, actor, task, language)
            for actor, task, language in zip(actors[:len(languages)], tasks, languages, strict=True)
        }
        reads = [pool.submit(_capacity_reads, actors[i::CAPACITY_READERS]) for i in range(CAPACITY_READERS)]
        latencies = sorted(value for read in reads for value in read.result())
        verdicts = {language: round(job.result(), 1) for language, job in jobs.items()}
    if len(latencies) != CAPACITY_ACCOUNTS:
        raise AssertionError("Прогон не собрал все замеры чтения")
    result = {
        "accounts": CAPACITY_ACCOUNTS,
        "read_parallelism": CAPACITY_READERS,
        "reads": len(latencies),
        "api_p95_ms": round(latencies[(95 * len(latencies) - 1) // 100], 1),
        "graded_verdict_ms": verdicts,
        "workload_ms": round((perf_counter_ns() - start) / 1e6, 1),
    }
    (evidence / "capacity.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


def _wait_recovery_marker(evidence: Path, target: str, phase: str, timeout: int) -> None:
    failed = evidence / f"{target}-recovery.failed"
    asserts.wait(
        lambda: (evidence / f"{target}-{phase}").is_file() or failed.is_file(),
        timeout=timeout, interval=0.2, message=f"Не дождались фазы {target}-{phase}",
    )
    if failed.is_file():
        raise RuntimeError(f"Хост не завершил перезапуск {target}")


def _check_recovery_history(api, actor, task: Task, expected_ids: set[str]) -> None:
    page = api.my_code_submissions(actor, task.id, limit=10)
    asserts.equal(len(page.items), len(expected_ids), "В истории нет лишних записей")
    asserts.equal({item.id for item in page.items}, expected_ids, "Контрольные посылки остались в истории")
    asserts.is_true(
        all(item.status == "completed" and item.verdict == "accepted" for item in page.items),
        "В истории сохранены итоговые вердикты",
    )


@pytest.mark.skipif(os.getenv("GRADED_BROKER_RECOVERY") != "1", reason="Use run_graded_e2e.py --broker-recovery")
@pytest.mark.timeout(360)
def test_broker_recovery_keeps_accepted_submission(api, regular_user, publish_programming_task):
    evidence = _isolated_evidence()
    task = _publish_echo_task(publish_programming_task, "Broker restart", "python")
    source = PROGRAMS["python"]["echo"]
    control = _wait(api, regular_user, api.submit_source(regular_user, task, source, run_mode="graded"))
    asserts.equal(control.verdict, "accepted", "Контрольная посылка выполнена до перезапуска")

    (evidence / "broker-stop.request").touch(exist_ok=False)
    _wait_recovery_marker(evidence, "broker", "stopped", 45)
    start = perf_counter_ns()
    key = generate.uuid4()
    queued = api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=key)
    repeated = api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=key)
    reread = api.get_code_submission(regular_user, queued.id, include_run_mode=True)
    asserts.equal(repeated.id, queued.id, "Повтор вернул тот же ID")
    asserts.equal(reread.status, "queued", "Принятая посылка доступна, пока Kafka остановлена")
    if queued.id == control.id:
        raise AssertionError("Новая посылка совпала с контрольной")
    (evidence / "broker-probe.confirmed").touch(exist_ok=False)

    _wait_recovery_marker(evidence, "broker", "ready", 85)
    recovered = _wait(api, regular_user, queued)
    elapsed = (perf_counter_ns() - start) / 1e6
    asserts.equal(recovered.verdict, "accepted", "Посылка выполнена после запуска Kafka")
    assert recovered.runMode == "graded" and not recovered.tests
    _check_recovery_history(api, regular_user, task, {control.id, queued.id})
    result = {"confirmed_during_outage": 1, "observed_lost": 0, "observed_duplicates": 0,
              "submit_to_observed_verdict_ms": round(elapsed, 1)}
    (evidence / "broker-recovery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


def _db_unavailable(error: HttpError) -> bool:
    errors = (error.response or {}).get("errors", [])
    return len(errors) == 1 and errors[0]["extensions"]["code"] in {
        "INTERNAL", "INTERNAL_ERROR", "INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE",
    }


@pytest.mark.skipif(os.getenv("GRADED_DB_RECOVERY") != "1", reason="Use run_graded_e2e.py --db-recovery")
@pytest.mark.timeout(360)
def test_db_recovery_preserves_submission_history(api, regular_user, publish_programming_task):
    evidence = _isolated_evidence()
    task = _publish_echo_task(publish_programming_task, "Tasks DB restart", "python")
    source = PROGRAMS["python"]["echo"]
    control_key = generate.uuid4()
    new_key = generate.uuid4()

    with report.step("Проверить посылку до остановки БД"):
        control = _wait(api, regular_user, api.submit_source(
            regular_user, task, source, run_mode="graded", idempotency_key=control_key,
        ))
        asserts.equal(control.verdict, "accepted", "Контрольная посылка выполнена")

    with report.step("API не подтверждает запись при остановленной БД"):
        (evidence / "db-stop.request").touch(exist_ok=False)
        _wait_recovery_marker(evidence, "db", "stopped", 45)
        start = perf_counter_ns()
        with pytest.raises(HttpError) as exc:
            api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=new_key)
        asserts.is_true(_db_unavailable(exc.value), "API вернул техническую ошибку")
        (evidence / "db-probe.confirmed").touch(exist_ok=False)

    def read_control():
        try:
            return api.get_code_submission(regular_user, control.id, include_run_mode=True)
        except HttpError as error:
            if not _db_unavailable(error):
                raise
            return None

    with report.step("После запуска БД чтение и ключ идемпотентности сохранились"):
        _wait_recovery_marker(evidence, "db", "ready", 85)
        reread = asserts.wait(read_control, timeout=30, interval=0.5, message="Посылка снова доступна")
        read_ms = (perf_counter_ns() - start) / 1e6
        asserts.equal(reread.id, control.id, "ID посылки сохранился")
        asserts.equal(reread.verdict, "accepted", "Вердикт сохранился")
        asserts.equal(reread.status, "completed", "Статус посылки сохранился")
        repeated = api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=control_key)
        asserts.equal(repeated.id, control.id, "Повтор старого запроса вернул тот же ID")
        _check_recovery_history(api, regular_user, task, {control.id})

    with report.step("Повторить отклоненную отправку после запуска БД"):
        recovered = _wait(api, regular_user, api.submit_source(
            regular_user, task, source, run_mode="graded", idempotency_key=new_key,
        ))
        asserts.not_equal(recovered.id, control.id, "Новая посылка получила собственный ID")
        _check_recovery_history(api, regular_user, task, {control.id, recovered.id})

    result = {
        "writes_rejected_during_outage": 1,
        "observed_lost": 0,
        "observed_duplicates": 0,
        "outage_probe_to_read_ms": round(read_ms, 1),
        "outage_probe_to_observed_verdict_ms": round((perf_counter_ns() - start) / 1e6, 1),
    }
    (evidence / "db-recovery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


@pytest.mark.skipif(os.getenv("GRADED_DISK_RECOVERY") != "1", reason="Use run_graded_e2e.py --disk-recovery")
@pytest.mark.timeout(360)
def test_disk_recovery_rolls_back_rejected_submission(api, regular_user, publish_programming_task):
    evidence = _isolated_evidence()
    task = _publish_echo_task(publish_programming_task, "Outbox disk full", "python")
    source = PROGRAMS["python"]["echo"]
    control = _wait(api, regular_user, api.submit_source(regular_user, task, source, run_mode="graded"))
    asserts.equal(control.verdict, "accepted", "Посылка до сбоя выполнена")
    # The comment forces new outbox pages even after PostgreSQL compresses the payload.
    large_source = source + "# " + b64encode(Random(172).randbytes(64 * 1024)).decode("ascii") + "\n"
    key = generate.uuid4()

    with report.step("Проверить откат записи при заполненном outbox"):
        (evidence / "disk-fill.request").touch(exist_ok=False)
        _wait_recovery_marker(evidence, "disk", "full", 65)
        start = perf_counter_ns()
        with pytest.raises(HttpError) as exc:
            api.submit_source(regular_user, task, large_source, run_mode="graded", idempotency_key=key)
        asserts.is_true(_db_unavailable(exc.value), "API вернул техническую ошибку")
        _check_recovery_history(api, regular_user, task, {control.id})
        (evidence / "disk-rejection.confirmed").touch(exist_ok=False)

    with report.step("Повторить отправку после освобождения места"):
        _wait_recovery_marker(evidence, "disk", "released", 45)
        repeated = _wait(api, regular_user, api.submit_source(
            regular_user, task, large_source, run_mode="graded", idempotency_key=key,
        ))
        asserts.not_equal(repeated.id, control.id, "После повтора есть новая посылка")
        _check_recovery_history(api, regular_user, task, {control.id, repeated.id})

    result = {
        "writes_rejected_while_full": 1,
        "observed_partial_writes": 0,
        "observed_lost": 0,
        "observed_duplicates": 0,
        "disk_probe_to_observed_verdict_ms": round((perf_counter_ns() - start) / 1e6, 1),
    }
    (evidence / "disk-recovery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


@pytest.mark.skipif(os.getenv("GRADED_WORKER_RECOVERY") != "1", reason="Use run_graded_e2e.py --backlog")
@pytest.mark.timeout(360)
def test_worker_recovers_queued_burst(api, regular_user, scenario_data, publish_programming_task):
    evidence = _isolated_evidence()
    size = int(os.environ["GRADED_BACKLOG_SIZE"])
    per_user = 3
    if not per_user <= size <= 8:
        raise ValueError("The backlog scenario needs three to eight accepted submissions")
    other_actors = [scenario_data.user() for _ in range(size - per_user)]
    task = _publish_echo_task(publish_programming_task, "Sandbox backlog", "python")
    source = PROGRAMS["python"]["echo"]
    control = _wait(api, regular_user, api.submit_source(regular_user, task, source, run_mode="graded"))
    asserts.equal(control.verdict, "accepted", "Контрольная посылка выполнена")
    retry_key = generate.uuid4()

    with report.step("Отправить серию посылок при остановленном воркере"):
        (evidence / "worker-stop.request").touch(exist_ok=False)
        _wait_recovery_marker(evidence, "worker", "stopped", 90)
        first = [api.submit_source(regular_user, task, source, run_mode="graded") for _ in range(per_user)]
        with pytest.raises(HttpError) as rejected:
            api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=retry_key)
        asserts.equal(
            rejected.value.response, {"errors": [{"extensions": {"code": "RATE_LIMITED"}}]},
            "Посылка сверх личного лимита отклонена",
        )
        submitted = first + [api.submit_source(actor, task, source, run_mode="graded") for actor in other_actors]
        start = perf_counter_ns()
        actors = [regular_user] * per_user + other_actors
        first_ids = {item.id for item in first}
        owners = {item.id: actor for item, actor in zip(submitted, actors, strict=True)}
        asserts.equal(len(owners), size, "У каждой посылки свой ID")
        asserts.is_false(control.id in owners, "Контрольной посылки нет в новой серии")
        asserts.is_true(all(item.status == "queued" for item in submitted), "Все посылки приняты в очередь")
        (evidence / "worker-probe.confirmed").touch(exist_ok=False)

    def remaining_completed() -> bool:
        for submission_id in pending.copy():
            if current := _completed(api, owners[submission_id], submission_id):
                asserts.equal(current.verdict, "accepted", "Посылка из очереди выполнена")
                pending.remove(submission_id)
        return not pending

    with report.step("После запуска воркера дождаться вердиктов и нулевого lag"):
        _wait_recovery_marker(evidence, "worker", "ready", 135)
        pending = set(owners)
        asserts.wait(remaining_completed, timeout=120, interval=1, message="Все посылки из очереди выполнены")
        elapsed = (perf_counter_ns() - start) / 1e6
        history_ids = {control.id} | first_ids
        _check_recovery_history(api, regular_user, task, history_ids)
        for submission_id, actor in owners.items():
            if submission_id not in first_ids:
                _check_recovery_history(api, actor, task, {submission_id})
        (evidence / "worker-verdicts.confirmed").touch(exist_ok=False)
        _wait_recovery_marker(evidence, "worker", "drained", 52)

    with report.step("Повторить отклоненную отправку после разгрузки очереди"):
        retry = _wait(api, regular_user, api.submit_source(
            regular_user, task, source, run_mode="graded", idempotency_key=retry_key,
        ))
        asserts.is_false(retry.id in history_ids, "Повтор создал новую посылку")
        repeated = api.submit_source(regular_user, task, source, run_mode="graded", idempotency_key=retry_key)
        asserts.equal(repeated.id, retry.id, "Повтор с тем же ключом вернул тот же ID")
        _check_recovery_history(api, regular_user, task, history_ids | {retry.id})

    result = {
        "accepted_while_worker_stopped": size,
        "rejected_above_per_user_limit": 1,
        "accepted_after_retry": 1,
        "observed_lost": 0,
        "observed_duplicates": 0,
        "burst_accepted_to_observed_verdicts_ms": round(elapsed, 1),
    }
    (evidence / "worker-recovery.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


@pytest.mark.parametrize("language", ["python", "go"])
def test_samples_and_graded_on_the_real_judge(api, regular_user, publish_programming_task, language):
    program = PROGRAMS[language]
    hidden = f"fixture-private-suite-{generate.uuid4()}"
    with report.step("Публикуем версию задачи с открытым и закрытым кейсами"):
        current = publish_programming_task(
            f"Echo {language}",
            "Повторите входную строку.",
            language,
            [
                {"id": "suite-sample", "input": PUBLIC_INPUT, "output": PUBLIC_INPUT, "hidden": False},
                {"id": "suite-private", "input": hidden + "\n", "output": hidden + "\n", "hidden": True},
            ],
            program["echo"],
        )
    with report.step("Проверяем открытый пример"):
        sample = _wait(
            api,
            regular_user,
            api.submit_source(
                regular_user,
                current,
                program["echo"],
                language=language,
                run_mode="samples",
            ),
        )
        asserts.equal(sample.verdict, "accepted", "Открытый пример проходит")
        asserts.equal(
            [test.stdout.rstrip("\n") for test in sample.tests],
            [PUBLIC_INPUT.rstrip("\n")],
            "Видно только вывод открытого примера",
        )
    with report.step("Отправляем файл на закрытую проверку и повторяем тот же запрос"):
        key = generate.uuid4()
        first = api.submit_code(
            regular_user,
            current,
            program["echo"],
            program["filename"],
            language,
            key,
            run_mode="graded",
        )
        duplicate = api.submit_code(
            regular_user,
            current,
            program["echo"],
            program["filename"],
            language,
            key,
            run_mode="graded",
        )
        asserts.equal(duplicate.id, first.id, "Повтор с тем же ключом возвращает исходную посылку")
        asserts.equal(duplicate.executionId, first.executionId, "Повтор не создает новый запуск")
        with pytest.raises(HttpError, match="IDEMPOTENCY_KEY_CONFLICT"):
            api.submit_code(
                regular_user,
                current,
                program["sample"],
                program["filename"],
                language,
                key,
                run_mode="graded",
            )
        accepted = _wait(api, regular_user, first)
        asserts.equal(accepted.verdict, "accepted", "Решение проходит оба кейса")
        _check_private(accepted, hidden)
    results = [accepted]
    for source, verdict, step in (
        (program["sample"], "wrong_answer", "Решение, верное только на открытом примере, не проходит"),
        (program["overflow"], "output_limit_exceeded", "Проверка ограничивает размер вывода"),
        (program["wait"], "time_limit_exceeded", "Проверка ограничивает время запуска"),
    ):
        with report.step(step):
            submitted = api.submit_source(regular_user, current, source, language=language, run_mode="graded")
            result = _wait(api, regular_user, submitted)
            asserts.equal(result.verdict, verdict, "Вердикт реального Sandbox")
            _check_private(result, hidden)
            results.append(result)
    with report.step("Проверяем историю без закрытых данных"):
        page = api.my_code_submissions(regular_user, current.id)
        asserts.equal(
            {item.id for item in page.items}, {sample.id, *(item.id for item in results)}, "История без дублей"
        )
        for item in page.items:
            if item.id != sample.id:
                _check_private(item, hidden)
    if os.environ.get("GRADED_KAFKA_TLS") == "1":
        evidence = _isolated_evidence()
        (evidence / f"kafka-outcomes-{language}.json").write_text(json.dumps([
            {"submission_id": item.id, "verdict": item.verdict} for item in results
        ]), encoding="utf-8")


def test_python_dynamic_programming_upload(api, regular_user, publish_programming_task):
    solution = (
        "n, m = map(int, input().split())\n"
        "dp = [[0] * m for _ in range(n)]\n"
        "dp[0][0] = 1\n"
        "for i in range(n):\n"
        "    for j in range(m):\n"
        "        if i + 2 < n and j + 1 < m: dp[i + 2][j + 1] += dp[i][j]\n"
        "        if i + 1 < n and j + 2 < m: dp[i + 1][j + 2] += dp[i][j]\n"
        "print(dp[n - 1][m - 1])\n"
    )
    with report.step("Автор публикует набор с тремя открытыми и одним закрытым кейсом"):
        task = publish_programming_task(
            "Число путей коня",
            "Посчитайте пути ходами (2, 1) и (1, 2).",
            "python",
            [
                {"id": "dp-sample-a", "input": "3 2\n", "output": "1\n", "hidden": False},
                {"id": "dp-sample-b", "input": "4 4\n", "output": "2\n", "hidden": False},
                {"id": "dp-sample-c", "input": "1 1\n", "output": "1\n", "hidden": False},
                {"id": "suite-private", "input": "5 6\n", "output": "3\n", "hidden": True},
            ],
            solution,
        )
    with report.step("Студент загружает Python-файл и проходит все открытые примеры"):
        sample = _wait(
            api,
            regular_user,
            api.submit_code(
                regular_user,
                task,
                solution,
                filename="solve.py",
                run_mode="samples",
            ),
        )
        asserts.equal(sample.verdict, "accepted", "Корректный DP проходит открытые примеры")
        asserts.equal(len(sample.tests), 3, "Исполнены три публичных примера")
    with report.step("Корректный файл проходит закрытую проверку"):
        accepted = _wait(
            api,
            regular_user,
            api.submit_code(
                regular_user,
                task,
                solution,
                filename="solve.py",
                run_mode="graded",
            ),
        )
        asserts.equal(accepted.verdict, "accepted", "Эталон и решение студента проходят один набор")
        _check_private(accepted, "5 6")
    with report.step("Неверный файл получает wrong_answer без закрытых данных"):
        rejected = _wait(
            api,
            regular_user,
            api.submit_code(
                regular_user,
                task,
                "print(0)\n",
                filename="wrong.py",
                run_mode="graded",
            ),
        )
        asserts.equal(rejected.verdict, "wrong_answer", "Неверный результат отклонен")
        _check_private(rejected, "5 6")


def test_sqlite_graded_join(api, regular_user, scenario_data, publish_programming_task):
    hidden = f"fixture-private-suite-{generate.uuid4()}"
    with report.step("Публикуем задачу на JOIN с дублем в закрытом примере"):
        task = publish_programming_task(
            "Уроки по курсам",
            "Выведите название курса для каждого урока. Одинаковые названия не удаляйте.",
            "sqlite",
            [_sqlite_case("Sample course", 1, hidden=False), _sqlite_case(hidden, 2, hidden=True)],
            SQL_JOIN,
        )
    other_student = scenario_data.user()
    expected = {regular_user.user_id: [], other_student.user_id: []}
    for student, sql, verdict in (
        (regular_user, SQL_JOIN, "accepted"),
        (other_student, SQL_DISTINCT, "wrong_answer"),
        (regular_user, SQL_DISTINCT, "wrong_answer"),
    ):
        with report.step("Отправляем solution.sql, ожидаемый вердикт: {verdict}", verdict=verdict):
            submission = api.submit_code(
                student, task, sql, "solution.sql", "sqlite", generate.uuid4(), run_mode="graded"
            )
            result = _wait(api, student, submission)
            asserts.equal(result.language, "sqlite", "Посылка выполнена как SQLite")
            asserts.equal(result.verdict, verdict, "Вердикт учитывает дубли строк")
            _check_private(result, hidden)
            expected[student.user_id].append((result.id, verdict))

    with report.step("Каждый ученик листает только свои решения"):
        first, second = expected[regular_user.user_id], expected[other_student.user_id]
        asserts.equal(len({item_id for item_id, _ in (*first, *second)}), 3, "У каждой посылки свой ID")
        for student in (regular_user, other_student):
            own = expected[student.user_id]
            for offset, expected_item in enumerate(reversed(own)):
                page = api.my_code_submissions(student, task.id, limit=1, offset=offset)
                asserts.equal(
                    [(item.id, item.verdict) for item in page.items],
                    [expected_item],
                    "На странице только свое решение с ожидаемым вердиктом",
                )
                _check_private(page.items[0], hidden)
            end = api.my_code_submissions(student, task.id, limit=1, offset=len(own))
            asserts.is_empty(end.items, "Следующая страница пуста")
