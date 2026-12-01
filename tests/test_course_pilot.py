from __future__ import annotations

import json
import os
from pathlib import Path

import allure
import pytest

from src import asserts, report
from src.course_pilot import apply_pilot, load_pilot

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.tasks,
    pytest.mark.progress,
    pytest.mark.skipif(os.environ.get("GRADED_COURSE_PILOT") != "1", reason="Requires the isolated pilot fixture"),
]


@allure.title("Пилот курса: адресный импорт, повтор и учебный план")
def test_approved_course_import_and_plan(api, admin, regular_user, scenario_data):
    pilot = load_pilot(Path("/evidence/course-pilot-input.json"))
    with report.step("Автор создает одноименные курсы в двух отдельных программах"):
        courses = []
        for name in ("Local algorithms pilot", "Unchanged local course"):
            program_id = api.catalog.create_program(admin, name)
            course = api.catalog.create_course(admin, program_id, name=name, slug=pilot.course_slug)
            for index, item in enumerate(pilot.topics):
                api.catalog.create_topic(admin, course.id, title=item.slug, slug=item.slug, order=index)
            courses.append(course)
        target, other = courses
        before = api.catalog.topics(admin, other.id)

    with report.step("Импорт меняет пять тем выбранного курса, повтор не создает изменений"):
        changed = apply_pilot(api.catalog, admin, pilot, course_id=target.id, program_id=target.programId)
        repeated = apply_pilot(api.catalog, admin, pilot, course_id=target.id, program_id=target.programId)
        asserts.equal(changed, 5, "Заполнены пять тем")
        asserts.equal(repeated, 0, "Повтор не перезаписывает метаданные")
        asserts.equal(api.catalog.topics(admin, other.id), before, "Другой курс не изменен")
        topics = api.catalog.topics(admin, target.id)
        expected = {item.slug: item.learning_metadata.catalog_value() for item in pilot.topics}
        asserts.equal({topic.slug: topic.learningMetadata for topic in topics}, expected, "Каталог сохранил весь пилот")

    with report.step("Автор публикует по одной задаче на каждую тему"):
        task_ids = set()
        for topic in topics:
            task = scenario_data.task(
                admin,
                title=f"Pilot {topic.slug}",
                statement="Выберите 4",
                options=[("4", True), ("5", False)],
                topic_id=topic.id,
            )
            api.change_task_status(admin, task.id, "published")
            task_ids.add(task.id)

    with report.step("План студента содержит цели тем без выдуманного прогресса"):
        plan = api.learning.practice_schedule(
            regular_user, [topic.id for topic in topics], 120, session_count=6, with_metadata=True
        )
        asserts.equal({item.taskId for item in plan.items}, task_ids, "В плане пять опубликованных задач")
        actual = {item.topicId: item.learningMetadata for item in plan.topicInsights}
        asserts.equal(actual, {topic.id: expected[topic.slug] for topic in topics}, "План получил данные каталога")
        asserts.equal({item.acceptedTasks for item in plan.topicInsights}, {0}, "Цели курса не считаются знаниями")
        asserts.equal(plan.totalMinutes, 50, "Время пяти задач не заменено двенадцатью часами курса")

    evidence = {
        "approved_by": pilot.approved_by,
        "scope": "isolated_local_pilot",
        "course_id": target.id,
        "program_id": target.programId,
        "course_slug": pilot.course_slug,
        "topics": len(topics),
        "estimated_minutes": sum(item.learning_metadata.estimated_minutes for item in pilot.topics),
        "first_import_changes": changed,
        "repeat_import_changes": repeated,
        "other_course_unchanged": True,
        "plan_metadata_preserved": True,
        "planned_tasks": len(plan.items),
        "planned_minutes": plan.totalMinutes,
    }
    Path("/evidence/course-pilot.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
