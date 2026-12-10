"""Приёмка публикации и согласования изменений учебного материала."""

from __future__ import annotations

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
    pytest.mark.skipif(
        os.getenv("OVM_E2E_ISOLATED_STACK") != "1"
        or os.getenv("OVM_MATERIAL_REVIEW_E2E") != "1"
        or _gateway.scheme != "http"
        or _gateway.hostname not in {"127.0.0.1", "localhost", "api-gateway"},
        reason="Requires a disposable stack with the real review candidate sources",
    ),
]


def _approve(api, author, proposal, reviewers):
    def assignments():
        current = api.materials.review(author, proposal.id, revision_id=proposal.head.id)
        return current.assignments if len(current.assignments) == 2 else None

    for assignment in asserts.wait(assignments, timeout=20, message="Назначены два рецензента"):
        api.materials.vote(
            reviewers[assignment.reviewerId], proposal_id=proposal.id, revision_id=proposal.head.id, decision="approve"
        )
    status = api.materials.review(author, proposal.id, revision_id=proposal.head.id)
    asserts.equal(status.outcome, "approved", "Оба рецензента одобрили актуальный текст")


def _published(api, reader, material_id):
    material = api.materials.detail(reader, material_id, published=True)
    if material is None or material.revision is None:
        pytest.fail("Читателю не удалось открыть опубликованную версию")
    return material.revision


@allure.title("Автор публикует материал и принимает согласованную правку")
def test_material_review_rebase_and_restore(api, admin, material_review_actors, scenario_data):
    topic, author, reviewer = material_review_actors
    contributor = scenario_data.user()
    second_reviewer = scenario_data.reviewer(admin, topic)
    reviewers = {actor.user_id: actor for actor in (reviewer, second_reviewer)}
    original = "# Очереди\n\nПервый пример."

    with report.step("Черновик доступен автору. Читатель не видит текст до публикации"):
        draft = api.materials.create_draft(
            author, title="Очереди", slug=f"review-{generate.uuid4()}", source=original, topic_ids=[topic]
        )
        if draft.revision is None:
            pytest.fail("Черновик сохранён без версии")
        for published_view in (False, True):
            with pytest.raises(HttpError) as hidden:
                api.materials.detail(contributor, draft.id, published=published_view)
            asserts.equal(
                hidden.value.response, {"errors": [{"extensions": {"code": "NOT_FOUND"}}]},
                "Черновик не открывается через карточку или публичное чтение",
            )

    with report.step("Автор публикует первую версию после согласования"):
        first = api.materials.submit_publication(author, material_id=draft.id, expected_revision_id=draft.revision.id)
        own = api.materials.change(author, first.id)
        asserts.equal(own.head.id, first.head.id, "Автор открывает свою заявку")
        history = api.materials.change_history(author, first.id)
        asserts.equal([entry.id for entry in history.items], [first.head.id], "Автор видит ревизию в истории")
        for read in (api.materials.change, api.materials.change_history):
            with pytest.raises(HttpError) as hidden:
                read(contributor, first.id)
            asserts.equal(
                hidden.value.response, {"errors": [{"extensions": {"code": "NOT_FOUND"}}]},
                "Постороннему недоступна заявка на публикацию и её история",
            )
        _approve(api, author, first, reviewers)
        initial = api.materials.merge(author, proposal_id=first.id, expected_head_id=first.head.id)
        asserts.is_true(_published(api, contributor, draft.id).source == original, "Читателю открыт исходный текст")

    with report.step("Новая правка сохраняет старое одобрение в истории"):
        proposal = api.materials.open_change(
            contributor, material_id=draft.id, base_revision_id=initial.publishedRevisionId, source="# Очереди\n\nВторой пример."
        )
        _approve(api, contributor, proposal, reviewers)
        amended = api.materials.append_change(
            contributor, proposal_id=proposal.id, expected_head_id=proposal.head.id,
            source="# Очереди\n\nУточнённый пример.",
        )
        old = api.materials.review(contributor, proposal.id, revision_id=proposal.head.id)
        current = api.materials.review(contributor, proposal.id, revision_id=amended.head.id)
        asserts.is_false(old.current, "Старые решения относятся к предыдущей версии")
        asserts.equal(len(old.decisions), 2, "Оба решения остались в истории")
        asserts.is_empty(current.decisions, "Новый текст требует отдельной проверки")
        with pytest.raises(HttpError) as approval_required:
            api.materials.merge(author, proposal_id=amended.id, expected_head_id=amended.head.id)
        asserts.equal(
            approval_required.value.response, {"errors": [{"extensions": {"code": "REVIEW_REQUIRED"}}]},
            "Предыдущее одобрение не разрешает публикацию нового текста",
        )
        _approve(api, contributor, amended, reviewers)

    with report.step("Автор публикует другое изменение. Прежнюю правку нужно обновить"):
        competing = api.materials.open_change(
            author, material_id=draft.id, base_revision_id=initial.publishedRevisionId,
            source="# Очереди\n\nПример из нового издания.",
        )
        _approve(api, author, competing, reviewers)
        latest = api.materials.merge(author, proposal_id=competing.id, expected_head_id=competing.head.id)
        with pytest.raises(HttpError) as conflict:
            api.materials.merge(author, proposal_id=amended.id, expected_head_id=amended.head.id)
        asserts.equal(
            conflict.value.response, {"errors": [{"extensions": {"code": "MERGE_CONFLICT"}}]},
            "Согласование не перезаписывает опубликованный текст",
        )

    with report.step("Участник переносит правку на актуальную версию и снова отдаёт её на проверку"):
        agreed = "# Очереди\n\nУточнённый пример из нового издания."
        rebased = api.materials.rebase_change(
            contributor, proposal_id=amended.id, expected_head_id=amended.head.id,
            base_revision_id=latest.publishedRevisionId, source=agreed,
        )
        asserts.equal(rebased.baseRevisionId, latest.publishedRevisionId, "Правка основана на актуальной публикации")
        asserts.not_equal(rebased.head.id, amended.head.id, "После переноса сохранена отдельная версия")
        _approve(api, contributor, rebased, reviewers)
        merged = api.materials.merge(author, proposal_id=rebased.id, expected_head_id=rebased.head.id)
        asserts.is_true(_published(api, contributor, draft.id).source == agreed, "Читатель видит согласованную правку")

    with report.step("Автор возвращает первоначальный текст с сохранением истории"):
        restored = api.materials.restore(
            author, material_id=draft.id, expected_published_revision_id=merged.publishedRevisionId,
            source_revision_id=initial.publishedRevisionId,
        )
        asserts.not_equal(restored.id, initial.publishedRevisionId, "Возврат создаёт новую ревизию")
        asserts.equal(restored.restoredFromRevisionId, initial.publishedRevisionId, "Указана исходная версия")
        visible = _published(api, contributor, draft.id)
        asserts.equal(visible.id, restored.id, "Читателю открылась новая версия после возврата")
        asserts.is_true(visible.source == original, "Читатель видит прежний текст")
