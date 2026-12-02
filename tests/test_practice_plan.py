"""Real gateway → entities/tasks/recommendations plan and submission feedback."""

import allure
import pytest

from src import asserts, report

pytestmark = [pytest.mark.e2e, pytest.mark.tasks, pytest.mark.progress]


@allure.title("Практика по теме: объяснение подборки меняется после неверного и верного ответа")
def test_practice_plan_recomputes_from_real_student_answers(api, admin, regular_user, scenario_data):
    """Автор связывает две задачи с новой темой; план учитывает реальные попытки студента."""
    with report.step("Автор создает тему и публикует две задачи"):
        topic_id = scenario_data.topic(admin, "Практика e2e")
        tasks = []
        for title in ("Сложение", "Умножение"):
            task = scenario_data.task(
                admin,
                title=title,
                statement="Выберите 4",
                options=[("4", True), ("5", False)],
                topic_id=topic_id,
            )
            tasks.append(task)
            api.change_task_status(admin, task.id, "published")

    with report.step("Студент выбирает тему и получает задачи с объяснением START_TOPIC"):
        plan = api.practice_plan(regular_user, [topic_id])
        asserts.equal(plan.policyVersion, "practice-v3", "План содержит актуальную версию политики")
        asserts.equal({item.taskId for item in plan.items}, {task.id for task in tasks}, "В плане обе задачи")
        asserts.equal({item.topicId for item in plan.items}, {topic_id}, "В плане только выбранная тема")
        asserts.equal({item.reasonCode for item in plan.items}, {"START_TOPIC"}, "Объяснение начала темы")
        asserts.equal(plan.totalMinutes, 20, "Две начальные задачи укладываются в бюджет")

    first = tasks[0]
    wrong = next(option for option in first.options if not option.isCorrect)
    right = next(option for option in first.options if option.isCorrect)
    with report.step("После ошибки план сначала предлагает другую задачу той же темы"):
        result = api.submit_answer(regular_user, first.id, first.taskVersionId, [wrong.id])
        asserts.equal(result.verdict, "wrong_answer", "Неверный ответ сохранен")
        plan = api.practice_plan(regular_user, [topic_id])
        asserts.equal(
            [item.taskId for item in plan.items], [tasks[1].id, first.id], "Новая задача идет перед ошибочной"
        )
        asserts.equal(plan.items[0].reasonCode, "PRACTICE_GAP", "Подборка учитывает ошибку")

    with report.step("После верного ответа в плане остается следующая задача"):
        result = api.submit_answer(regular_user, first.id, first.taskVersionId, [right.id])
        asserts.equal(result.verdict, "accepted", "Верный ответ сохранен")
        plan = api.practice_plan(regular_user, [topic_id])
        asserts.equal([item.taskId for item in plan.items], [tasks[1].id], "Осталась только нерешенная задача")
        asserts.equal(plan.items[0].reasonCode, "NEXT_CHALLENGE", "Подборка объясняет следующий шаг")

    with report.step("Без новых альтернатив план возвращает задачу с ошибкой"):
        remaining = tasks[1]
        wrong = next(option for option in remaining.options if not option.isCorrect)
        result = api.submit_answer(regular_user, remaining.id, remaining.taskVersionId, [wrong.id])
        asserts.equal(result.verdict, "wrong_answer", "Ошибка по второй задаче сохранена")
        plan = api.practice_plan(regular_user, [topic_id])
        asserts.equal([item.taskId for item in plan.items], [remaining.id], "Осталась задача для повторения")
        asserts.equal(plan.items[0].reasonCode, "PRACTICE_GAP", "План учитывает отсутствие альтернатив")
