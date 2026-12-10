"""Приёмка начислений, приватности и компенсаций на отдельном стенде."""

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
        os.getenv("OVM_RATING_E2E") != "1"
        or os.getenv("OVM_E2E_ISOLATED_STACK") != "1"
        or _gateway.scheme != "http"
        or _gateway.hostname not in {"127.0.0.1", "localhost", "api-gateway"},
        reason="Требуется одноразовый стенд с Kafka и Rating",
    ),
]


def _publication(api, author, reviewers, topic_id):
    note = api.materials.create_draft(
        author, title="Как устроена очередь", slug=f"note-{generate.uuid4()}",
        source="# Очередь\n\nПервый элемент выходит первым.", topic_ids=[topic_id], estimated_minutes=2,
    )
    if note.revision is None:
        pytest.fail("Черновик сохранён без версии")
    proposal = api.materials.submit_publication(author, material_id=note.id, expected_revision_id=note.revision.id)

    def assignments():
        current = api.materials.review(author, proposal.id, revision_id=proposal.head.id)
        return current.assignments if len(current.assignments) == 2 else None

    assigned = asserts.wait(assignments, message="Назначены два рецензента")
    with pytest.raises(HttpError) as self_review:
        api.materials.vote(author, proposal_id=proposal.id, revision_id=proposal.head.id, decision="approve")
    asserts.equal(
        self_review.value.response, {"errors": [{"extensions": {"code": "PERMISSION_DENIED"}}]},
        "Автор не может одобрить свой материал",
    )
    for item in assigned:
        api.materials.vote(
            reviewers[item.reviewerId], proposal_id=proposal.id, revision_id=proposal.head.id, decision="approve"
        )
    return api.materials.merge(author, proposal_id=proposal.id, expected_head_id=proposal.head.id)


def _assert_contribution(api, actor, points):
    asserts.wait(
        lambda: api.rating.balance(actor).contribution == points,
        timeout=20, message=f"Личный баланс за вклад равен {points}",
    )


def _submit_and_confirm_goal(api, student, topic_id, note, tasks, scenario_data):
    profile = api.learning.save_availability(student, weekly_minutes=60, timezone="UTC", expected_version=0)
    if profile.availability is None:
        pytest.fail("Недельное расписание не сохранено")
    goal = scenario_data.learner_goal(student, title="Разобраться с очередями", topic_ids=[topic_id], weekly_minutes=60)
    api.learning.skip_diagnostic(student, goal.id, goal_version=goal.version)
    plan_version = 0

    def planned():
        nonlocal plan_version
        plan = api.learning.generate_study_plan(
            student, goal.id, goal_version=goal.version,
            availability_version=profile.availability.version, plan_version=plan_version,
        )
        plan_version = plan.version
        items = [item for week in plan.weeks for item in week.items]
        return plan if plan.nextStep and any(item.resourceId == note.materialId for item in items) else None

    plan = asserts.wait(planned, timeout=16, interval=1, message="В плане доступен опубликованный материал")
    for _ in range(3):
        if plan.nextStep is None:
            pytest.fail("План остановился до независимой проверки")
        item = next(item for week in plan.weeks for item in week.items if item.ordinal == plan.nextStep)
        if item.stage == "independent_check":
            break
        plan = api.learning.advance_study_step(student, goal.id, plan_version=plan.version, ordinal=item.ordinal)
    else:
        pytest.fail("План не предложил независимую проверку")

    task = tasks[item.resourceId]
    option = next(option for option in task.options if option.isCorrect)
    result = api.submit_answer(student, task.id, item.revisionId, [option.id])
    asserts.equal(result.verdict, "accepted", "Сервис задач принял решение")

    def record():
        try:
            return api.learning.advance_study_step(
                student, goal.id, plan_version=plan.version, ordinal=item.ordinal, assess=True
            )
        except HttpError as error:
            if error.response == {"errors": [{"extensions": {"code": "GRADE_PENDING"}}]}:
                return None
            raise

    completed = asserts.wait(record, timeout=15, message="План получил результат проверки")
    asserts.is_true(completed.goalDemonstrated, "Оценка подтверждает цель")


@allure.title("Рейтинг учитывает подтверждённые решения, цель и рецензии")
def test_rating_user_journey(api, admin, regular_user, scenario_data):
    student = regular_user
    with report.step("Автор публикует материал. Оба независимых рецензента получают баллы"):
        topic_id = scenario_data.topic(admin, "Рейтинг за вклад")
        author = scenario_data.user()
        reviewers = {actor.user_id: actor for actor in (scenario_data.reviewer(admin, topic_id) for _ in range(2))}
        note = _publication(api, author, reviewers, topic_id)
        _assert_contribution(api, author, 10)
        for reviewer in reviewers.values():
            _assert_contribution(api, reviewer, 5)

    with report.step("При равных баллах порядок стабилен. Выход из рейтинга сохраняет личную историю"):
        for reviewer in reviewers.values():
            asserts.is_true(api.rating.set_visibility(reviewer, visible=True), "Участник включил публичный профиль")
        first = api.rating.leaderboard(mode="CONTRIBUTION", limit=1)
        if not first.nextCursor:
            pytest.fail("В рейтинге нет второй страницы")
        second = api.rating.leaderboard(mode="CONTRIBUTION", limit=1, cursor=first.nextCursor)
        rows = [*first.entries, *second.entries]
        asserts.equal([row.userId for row in rows], sorted(reviewers), "Равные баллы упорядочены по ID")
        asserts.equal([row.points for row in rows], [5, 5], "Участники получили по пять баллов")
        reviewer_id, reviewer = next(iter(reviewers.items()))
        asserts.is_false(api.rating.set_visibility(reviewer, visible=False), "Профиль снова скрыт")
        visible = {row.userId for row in api.rating.leaderboard(mode="CONTRIBUTION").entries}
        asserts.is_false(reviewer_id in visible, "Публичная таблица скрыла участника")
        asserts.equal(api.rating.history(reviewer).entries[0].points, 5, "Рецензент сохранил доступ к своим баллам")

    with report.step("Студент подтверждает цель и получает баллы за первое решение"):
        tasks = {}
        for index in range(3):
            task = scenario_data.task(
                admin, title=f"Задача про очереди {index + 1}", statement="Какое число чётное?",
                options=[("4", True), ("5", False)], topic_id=topic_id, estimated_minutes=2,
            )
            api.change_task_status(admin, task.id, "published")
            tasks[task.id] = task
        _submit_and_confirm_goal(api, student, topic_id, note, tasks, scenario_data)
        expected = [("first_solve", 10), ("goal_completed", 20)]

        def history():
            return sorted((entry.reason, entry.points) for entry in api.rating.history(student).entries)

        asserts.wait(lambda: history() == expected, timeout=20, message="Начислены баллы за решение и цель")

    with report.step("Отзыв материала отменяет редакторские баллы"):
        hidden = api.materials.hide_published(
            admin, material_id=note.materialId, published_revision_id=note.publishedRevisionId,
            moderation_version=0, reason="Проверка отзыва вклада",
        )
        asserts.is_true(hidden.hidden, "Материал отозван")
        _assert_contribution(api, author, 0)
        for reviewer in reviewers.values():
            _assert_contribution(api, reviewer, 0)
        entries = [(entry.reason, entry.points) for entry in api.rating.history(author).entries]
        asserts.equal(sorted(entries), [("edit_confirmed", 10), ("reversal", -10)], "История содержит выдачу и отмену")
        asserts.equal(history(), expected, "Учебные начисления остались прежними")
        asserts.equal(api.rating.balance(student).learning, 30, "Итог включает решение и цель по одному разу")
