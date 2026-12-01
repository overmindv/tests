from __future__ import annotations

import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from src import asserts, generate, report
from src.configuration import config
from src.http_error import HttpError

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("GRADED_KAFKA_TLS") != "1", reason="Requires the isolated named-client Kafka fixture"
    ),
]


def _feed_cards(api, actor, paths):
    found = {}
    for offset in range(0, 200, 50):
        page = api.feed.page(actor, limit=50, offset=offset)
        for card in page.items:
            if card.href in paths:
                found[card.href] = card
        if len(found) == len(paths) or len(page.items) < page.limit:
            break
    return found if len(found) == len(paths) else None


def _content_ready(api, actor):
    try:
        api.materials.catalog(actor, author_id=actor.user_id, limit=1)
    except HttpError as error:
        errors = error.response.get("errors", []) if isinstance(error.response, dict) else []
        if errors and all(
            isinstance(item, dict) and item.get("extensions", {}).get("code") == "SERVICE_UNAVAILABLE"
            for item in errors
        ):
            return False
        raise
    return True


def test_feed_and_content_delivery(api, admin, regular_user, scenario_data):
    if os.environ.get("GRADED_E2E") != "1" or config.BASE_URL != "http://api-gateway:8081":
        raise RuntimeError("Activity writes require the dedicated local graded fixture")
    phase = os.environ.get("GRADED_KAFKA_PHASE", "before")
    if phase not in {"before", "after"}:
        raise RuntimeError("Unexpected activity fixture phase")
    evidence = Path("/evidence")
    with report.step("Создаем события каталога и публикации задачи"):
        topic = scenario_data.topic(admin, "Kafka TLS")
        task = scenario_data.task(
            admin,
            title="Kafka TLS task",
            statement="Choose one",
            options=[("One", True), ("Two", False)],
            topic_id=topic,
        )
        api.change_task_status(admin, task.id, "published")
    with report.step("Проверяем карточки реальных событий в Feed"):
        topic_path, task_path = "/topics/" + topic, "/tasks/" + task.id
        cards = asserts.wait(
            lambda: _feed_cards(api, admin, {topic_path, task_path}),
            timeout=30,
            message="Feed получил каталог и задачу",
        )
        asserts.equal(cards[topic_path].kind, "topic_created", "Каталог доставлен через Kafka")
        asserts.equal(cards[task_path].kind, "task_published", "Публикация задачи доставлена через Kafka")
        if phase == "after":
            before = json.loads((evidence / "kafka-activity-before.json").read_text(encoding="utf-8"))
            previous_path = "/tasks/" + str(UUID(before["task_id"]))
            previous = asserts.wait(
                lambda: _feed_cards(api, admin, {previous_path}),
                timeout=30,
                message="Старая карточка сохранилась после рестарта",
            )
            asserts.equal(
                previous[previous_path].id, str(UUID(before["feed_task_id"])), "Рестарт не создал дубликат карточки"
            )
    with report.step("Создаем Content outbox через API черновика и ревизии"):
        asserts.wait(
            lambda: _content_ready(api, regular_user),
            timeout=30,
            message="Content доступен через gRPC Gateway",
        )
        draft = api.materials.create_draft(
            regular_user,
            title="Kafka content delivery",
            slug="kafka-" + generate.uuid4(),
            source="# Draft",
            topic_ids=[topic],
        )
        saved = api.materials.save_draft(
            regular_user,
            material_id=draft.id,
            expected_revision_id=draft.revision.id,
            source="# Updated draft",
            message="Updated fixture",
        )
    receipt = {
        "material_id": draft.id,
        "revision_id": saved.id,
        "topic_id": topic,
        "task_id": task.id,
        "feed_task_id": cards[task_path].id,
        "feed_catalog_id": cards[topic_path].id,
    }
    (evidence / f"kafka-activity-{phase}.json").write_text(json.dumps(receipt), encoding="utf-8")
