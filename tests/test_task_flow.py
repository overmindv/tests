"""Задачи с выбором ответа, история решений и прием ссылок для сбора."""

import allure
import pytest

from src import asserts, report

pytestmark = [pytest.mark.e2e, pytest.mark.tasks]


@allure.title("Задача: создание, публикация, решение с верным и неверным ответом, история")
def test_task_solve_wrong_then_right(api, admin, regular_user, scenario_data):
    """Полный путь работоспособности: задача -> решение -> прогресс пользователя."""
    with report.step("1. Администратор создаёт задачу с двумя вариантами ответа"):
        task = scenario_data.task(
            admin,
            topic_id=scenario_data.topic(admin, "Тест выбора варианта"),
            title="Чему равно 2 + 2?",
            statement="Выберите единственный верный вариант.",
            options=[("4", True), ("5", False)],
            task_type="single_choice",
            difficulty="easy",
        )
        correct_option = next(o for o in task.options if o.isCorrect)
        wrong_option = next(o for o in task.options if not o.isCorrect)
        asserts.equal(task.status, "draft", "Новая задача создаётся в статусе draft")

    with report.step("2. Администратор публикует задачу"):
        published = api.change_task_status(admin, task.id, "published")
        asserts.equal(published["status"], "published", "Задача должна стать published")

    with report.step("3. Пользователь отправляет неверный ответ"):
        wrong = api.submit_answer(regular_user, task.id, task.taskVersionId, [wrong_option.id])
        asserts.equal(wrong.verdict, "wrong_answer", "Неверный ответ -> verdict wrong_answer")
        asserts.is_false(wrong.correct, "correct=false для неверного ответа")

    with report.step("4. Пользователь отправляет верный ответ"):
        right = api.submit_answer(regular_user, task.id, task.taskVersionId, [correct_option.id])
        asserts.equal(right.verdict, "accepted", "Верный ответ -> verdict accepted")
        asserts.is_true(right.correct, "correct=true для верного ответа")

    with report.step("5. Прогресс пользователя содержит оба решения"):
        history = api.my_submissions(regular_user, task.id)
        asserts.equal(len(history), 2, "В истории пользователя должно быть 2 решения")
        verdicts = {s["verdict"] for s in history}
        asserts.equal(verdicts, {"accepted", "wrong_answer"}, "В истории оба исхода")

    with report.step("6. Данные изолированы: у каждого решения свой результат"):
        for submission in history:
            assert submission["verdict"] in {"accepted", "wrong_answer"}


@allure.title("Ссылка внешней задачи принята в очередь сбора")
def test_task_collection_queues_job(api, admin):
    """Проверяет прием джобы, без ожидания внешнего парсинга и модерации."""
    with report.step("Администратор передает ссылку для сбора"):
        job = api.start_task_collection(
            admin,
            website_urls=["https://codeforces.com/problemset/problem/4/A"],
        )
        asserts.equal(job["status"], "queued", "Джоба сбора создаётся в статусе queued")
        asserts.is_not_empty(job["id"], "Джобе присвоен id")
        asserts.is_not_empty(job["idempotencyKey"], "У джобы есть idempotencyKey")
