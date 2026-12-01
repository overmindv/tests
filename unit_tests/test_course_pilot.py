from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from src.api.catalog import CatalogCourse, CatalogGateway, CatalogTopic, LearningMetadata
from src.api.gateway import AuthContext
from src.course_pilot import CoursePilot, apply_pilot, load_pilot

ACTOR = AuthContext(token="fixture-only", user_id="author", email="author@example.test", username="author")
SLUGS = ("complexity", "sorting", "data-structures", "derevya", "grafy")


@pytest.fixture
def payload():
    return {
        "course_slug": "algorithms",
        "status": "approved_for_local_pilot",
        "approved_by": "leonidlivshits05",
        "topics": [
            {"slug": slug, "learning_metadata": {"estimated_minutes": minutes, "outcomes": ["Explain"]}}
            for slug, minutes in zip(SLUGS, (90, 150, 120, 150, 210), strict=True)
        ],
    }


def topic(slug):
    return CatalogTopic(
        id=slug,
        courseId="selected",
        parentTopicId=None,
        title=slug,
        slug=slug,
        description="Keep this description",
        orderIndex=2,
        difficulty="basic",
        status="active",
    )


def test_loads_only_bounded_approved_twelve_hour_pilot(tmp_path, payload):
    path = tmp_path / "pilot.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert len(load_pilot(path).topics) == 5
    path.write_bytes(b" " * (64 * 1024 + 1))
    with pytest.raises(ValueError, match="64 KiB"):
        load_pilot(path)


@pytest.mark.parametrize(
    "change",
    [
        lambda data: data.update(status="editor_review"),
        lambda data: data.update(approved_by="someone-else"),
        lambda data: data["topics"][0].update(slug="sorting"),
        lambda data: data["topics"][0]["learning_metadata"].update(estimated_minutes=0),
        lambda data: data["topics"][0]["learning_metadata"].update(estimated_minutes=91),
        lambda data: data["topics"][0]["learning_metadata"].update(outcomes=["А" * 129]),
        lambda data: data["topics"][0]["learning_metadata"].update(outcomes=["x", "X"]),
        lambda data: data["topics"][0]["learning_metadata"].update(outcomes=[" x"]),
        lambda data: data["topics"][0]["learning_metadata"].update(outcomes=["x\n"]),
        lambda data: data["topics"][0]["learning_metadata"].update(outcomes=[str(i) for i in range(9)]),
    ],
)
def test_rejects_unapproved_or_invalid_pilot(payload, change):
    change(payload)
    with pytest.raises(ValidationError):
        CoursePilot.model_validate(payload)


def test_scoped_import_is_repeatable_and_keeps_topic_fields(payload):
    pilot = CoursePilot.model_validate(payload)
    catalog = Mock(spec=CatalogGateway)
    catalog.course.return_value = CatalogCourse(id="selected", programId="program", name="Pilot", slug="algorithms")
    current = [topic(slug) for slug in SLUGS]
    catalog.topics.return_value = current

    def save(actor, original, metadata):
        original.learningMetadata = metadata
        return original

    catalog.set_learning_metadata.side_effect = save
    assert apply_pilot(catalog, ACTOR, pilot, course_id="selected", program_id="program") == 5
    assert apply_pilot(catalog, ACTOR, pilot, course_id="selected", program_id="program") == 0
    assert catalog.set_learning_metadata.call_count == 5
    assert all(item.description == "Keep this description" and item.courseId == "selected" for item in current)
    catalog.course.assert_called_with(ACTOR, "selected")
    catalog.topics.assert_called_with(ACTOR, "selected")


@pytest.mark.parametrize("problem", ["program", "missing-topic", "inactive", "wrong-course", "duplicate"])
def test_invalid_scope_fails_before_first_write(payload, problem):
    catalog = Mock(spec=CatalogGateway)
    catalog.course.return_value = CatalogCourse(id="selected", programId="program", name="Pilot", slug="algorithms")
    current = [topic(slug) for slug in SLUGS]
    if problem == "missing-topic":
        current.pop()
    elif problem == "inactive":
        current[-1].status = "hidden"
    elif problem == "wrong-course":
        current[-1].courseId = "other"
    elif problem == "duplicate":
        current.append(current[-1])
    catalog.topics.return_value = current
    with pytest.raises(ValueError):
        apply_pilot(
            catalog,
            ACTOR,
            CoursePilot.model_validate(payload),
            course_id="selected",
            program_id="wrong" if problem == "program" else "program",
        )
    catalog.set_learning_metadata.assert_not_called()


def test_catalog_update_preserves_fields_and_keeps_values_out_of_query():
    gql = Mock()
    item = topic("sorting")
    metadata = {"estimatedMinutes": 150, "outcomes": ['Explain "quoted" input']}
    gql.execute.return_value = {"updateTopic": {**item.model_dump(), "learningMetadata": metadata}}
    gateway = CatalogGateway(gql)
    saved = gateway.set_learning_metadata(ACTOR, item, LearningMetadata(**metadata))
    assert saved.learningMetadata.outcomes == metadata["outcomes"]
    args, kwargs = gql.execute.call_args
    assert metadata["outcomes"][0] not in args[1]
    assert args[2]["input"] == {
        **item.model_dump(exclude={"id", "status", "learningMetadata"}),
        "learningMetadata": metadata,
    }
    assert kwargs == {"token": ACTOR.token, "capture_body": False}
