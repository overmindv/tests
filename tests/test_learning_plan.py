"""Проверка учебного плана с реальными задачами и оценками."""

import os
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
        os.getenv("OVM_E2E_ISOLATED_STACK") != "1"
        or os.getenv("OVM_ADAPTIVE_PLAN_E2E") != "1"
        or _gateway.scheme != "http"
        or _gateway.hostname not in {"127.0.0.1", "localhost", "api-gateway"},
        reason="Требуется отдельный стенд с диагностикой и адаптивными планами",
    ),
]


def _publish_note(api, admin, scenario_data, topic_id):
    author = scenario_data.user()
    reviewers = {actor.user_id: actor for actor in (scenario_data.reviewer(admin, topic_id) for _ in range(2))}
    note = api.materials.create_draft(
        author, title="Как устроена очередь", slug=f"queue-{generate.uuid4()}",
        source="# Очередь\n\nПервый элемент выходит первым.", topic_ids=[topic_id], estimated_minutes=2,
    )
    if note.revision is None:
        pytest.fail("Черновик сохранён без версии")
    proposal = api.materials.submit_publication(author, material_id=note.id, expected_revision_id=note.revision.id)

    def assignments():
        current = api.materials.review(author, proposal.id, revision_id=proposal.head.id)
        return current.assignments if len(current.assignments) == 2 else None

    for assignment in asserts.wait(assignments, message="Назначены рецензенты для учебного текста"):
        api.materials.vote(
            reviewers[assignment.reviewerId], proposal_id=proposal.id, revision_id=proposal.head.id, decision="approve"
        )
    merged = api.materials.merge(author, proposal_id=proposal.id, expected_head_id=proposal.head.id)
    return note.id, merged.publishedRevisionId


@allure.title("Студент проходит диагностику и получает учебный план")
def test_adaptive_learning_plan(api, admin, regular_user, scenario_data):
    with report.step("Автор публикует вопросы для диагностики и практики"):
        slug = f"adaptive-{generate.uuid4()}"
        program = api.catalog.create_program(admin, f"Практика по алгоритмам {slug}")
        course = api.catalog.create_course(admin, program, name="Алгоритмы", slug=slug)
        topic = api.catalog.create_topic(admin, course.id, title="Очереди", slug="queues", order=0)
        advanced = api.catalog.create_topic(admin, course.id, title="Двусторонние очереди", slug="deques", order=1)
        prerequisite = api.catalog.add_prerequisite(admin, topic_id=advanced.id, prerequisite_id=topic.id)
        asserts.equal(prerequisite, topic.id, "Сложная тема требует базовую")
        tasks = {}
        for number in range(4):
            task = scenario_data.task(
                admin,
                title=f"Очереди: вопрос {number + 1}",
                statement="Какое число чётное?",
                options=[("4", True), ("5", False)],
                topic_id=topic.id, estimated_minutes=2,
            )
            api.change_task_status(admin, task.id, "published")
            tasks[task.id] = task
        advanced_task = scenario_data.task(
            admin, title="Двусторонние очереди", statement="Сколько концов у очереди?",
            options=[("Два", True), ("Три", False)], topic_id=advanced.id, estimated_minutes=2,
        )
        api.change_task_status(admin, advanced_task.id, "published")
        note_id, note_revision = _publish_note(api, admin, scenario_data, topic.id)

    with report.step("Студент сохраняет недельный бюджет и создаёт цель"):
        profile = api.learning.save_availability(regular_user, weekly_minutes=60, timezone="UTC", expected_version=0)
        if profile.availability is None:
            pytest.fail("Недельное расписание не сохранено")
        goal = scenario_data.learner_goal(
            regular_user, title="Разобраться с очередями", topic_ids=[topic.id, advanced.id], weekly_minutes=60
        )
        asserts.equal(api.learning.learner_goal(regular_user, goal.id), goal, "Цель доступна при повторном входе")

    with report.step("Студент проходит диагностическую проверку"):
        diagnostic = api.learning.start_diagnostic(regular_user, goal.id, goal_version=goal.version, budget_minutes=2)
        asserts.equal(len(diagnostic.tasks), 1, "В бюджет диагностики входит один вопрос")
        pending = api.learning.finish_diagnostic(
            regular_user, goal.id, goal_version=goal.version, session_id=diagnostic.id
        )
        if pending.report is None:
            pytest.fail("Нет отчёта о начальной диагностике")
        asserts.equal(pending.report.assessed, 0, "Назначение задач само по себе не даёт оценок")
        for item in diagnostic.tasks:
            task = {**tasks, advanced_task.id: advanced_task}[item.taskId]
            answer = next(option for option in task.options if not option.isCorrect)
            result = api.submit_answer(regular_user, item.taskId, item.taskVersionId, [answer.id])
            asserts.equal(result.verdict, "wrong_answer", "Решение проверяется сервисом задач")

        def diagnostic_report():
            current = api.learning.finish_diagnostic(
                regular_user, goal.id, goal_version=goal.version, session_id=diagnostic.id
            )
            return current.report if current.status == "finalized" else None

        evidence = asserts.wait(diagnostic_report, timeout=30, message="Диагностика получила оценки из сервиса задач")
        asserts.equal(evidence.assessed, len(diagnostic.tasks), "В отчёт попали оценки назначенных задач")
        coverage = next(row for row in evidence.topics if row.topicId == diagnostic.tasks[0].topicId)
        asserts.equal(coverage.uncertainty, "limited", "Одна задача даёт ограниченное наблюдение")
        unassessed = next(row for row in evidence.topics if row.topicId != diagnostic.tasks[0].topicId)
        asserts.equal(unassessed.uncertainty, "no_evidence", "По непроверенной теме уровень остаётся неизвестным")
        asserts.equal(coverage.observation, "not_demonstrated", "Неверный ответ не подтверждает знание темы")

    with report.step("Студент видит план в рамках сохранённого бюджета"):
        plan_version = 0

        def generate_plan():
            nonlocal plan_version
            current = api.learning.generate_study_plan(
                regular_user, goal.id, goal_version=goal.version,
                availability_version=profile.availability.version, plan_version=plan_version,
            )
            plan_version = current.version
            note_available = any(
                step.resourceId == note_id and step.revisionId == note_revision
                for week in current.weeks
                for step in week.items
            )
            return current if note_available and current.nextStep is not None else None

        plan = asserts.wait(generate_plan, timeout=16, interval=1, message="План дождался опубликованных ресурсов")
        asserts.equal(plan.weeklyMinutes, 60, "Используется сохранённый недельный бюджет")
        asserts.equal(api.learning.study_plan(regular_user, goal.id), plan, "План доступен после повторного открытия")

        reader = scenario_data.user()
        with pytest.raises(HttpError) as hidden:
            api.learning.study_plan(reader, goal.id)
        asserts.equal(
            hidden.value.response, {"errors": [{"extensions": {"code": "NOT_FOUND"}}]},
            "Другой студент не может открыть план по ID цели",
        )

        asserts.is_true(all(week.plannedMinutes <= week.capacityMinutes <= 60 for week in plan.weeks), "Недели укладываются в бюджет")
        items = [item for week in plan.weeks for item in week.items]
        first = next(item for item in items if item.ordinal == plan.nextStep)
        asserts.equal((first.resourceId, first.revisionId), (note_id, note_revision), "Сначала читаем базовую тему")
        asserts.is_false(plan.goalDemonstrated, "Планирование не означает выполнение цели")

    with report.step("Студент читает материал, а проверку проходит через настоящее решение"):
        published = api.materials.detail(regular_user, note_id, published=True)
        if published is None or published.revision is None:
            pytest.fail("Материал плана недоступен читателю")
        asserts.equal(published.revision.id, note_revision, "Открылась та же опубликованная версия")
        plan = api.learning.advance_study_step(regular_user, goal.id, plan_version=plan.version, ordinal=first.ordinal)
        read_step = next(step for week in plan.weeks for step in week.items if step.ordinal == first.ordinal)
        asserts.is_true(read_step.activityCompletedAt is not None, "Чтение отмечено как выполненное")
        asserts.equal(read_step.assessment, None, "Чтение не считается проверкой знаний")
        for _ in items:
            if plan.nextStep is None:
                pytest.fail("План остановился до независимой проверки")
            next_item = next(item for week in plan.weeks for item in week.items if item.ordinal == plan.nextStep)
            asserts.equal(next_item.topicId, topic.id, "Зависимая тема ждёт подтверждения базовой")
            if next_item.stage == "independent_check":
                break
            plan = api.learning.advance_study_step(
                regular_user, goal.id, plan_version=plan.version, ordinal=next_item.ordinal
            )
        else:
            pytest.fail("План не предложил независимую проверку")
        task = tasks[next_item.resourceId]
        right = next(option for option in task.options if option.isCorrect)

        def assess():
            try:
                return api.learning.advance_study_step(
                    regular_user, goal.id, plan_version=plan.version, ordinal=next_item.ordinal, assess=True
                )
            except HttpError as error:
                if error.response == {"errors": [{"extensions": {"code": "GRADE_PENDING"}}]}:
                    return None
                raise

        asserts.equal(assess(), None, "Нельзя подтвердить проверку до оценки решения")
        result = api.submit_answer(regular_user, task.id, next_item.revisionId, [right.id])
        asserts.equal(result.verdict, "accepted", "Сервис задач принял правильное решение")
        assessed = asserts.wait(assess, message="В плане отображается подтверждённая оценка")
        item = next(item for week in assessed.weeks for item in week.items if item.ordinal == next_item.ordinal)
        if item.assessment is None:
            pytest.fail("Оценка не сохранена в плане")
        asserts.equal(item.assessment.verdict, "accepted", "План использует результат проверки задачи")

    with report.step("Студент меняет бюджет, а пересчёт сохраняет подтверждённый результат"):
        api.learning.plan_feedback(
            regular_user, goal.id, plan_version=assessed.version, action="SET_BUDGET", weekly_minutes=50
        )

        def updated_plan():
            current = api.learning.study_plan(regular_user, goal.id)
            return current if current.version > assessed.version and current.weeklyMinutes == 50 else None

        replanned = asserts.wait(updated_plan, timeout=16, message="После изменения бюджета сформировался новый план")
        checked = [
            step.assessment
            for week in replanned.weeks
            for step in week.items
            if step.resourceId == task.id and step.revisionId == next_item.revisionId and step.assessment is not None
        ]
        asserts.equal(checked, [item.assessment], "Пересчёт сохраняет единственную оценку")
        asserts.is_true(
            all(week.plannedMinutes <= week.capacityMinutes <= 50 for week in replanned.weeks),
            "Пересчёт соблюдает новый бюджет",
        )
