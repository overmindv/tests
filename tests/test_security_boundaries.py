import os
from collections.abc import Callable

import allure
import pytest

from src import asserts, generate, report
from src.api.saved_plan_fixture import MATERIAL_ID, seed_saved_plan
from src.http_error import HttpError

pytestmark = pytest.mark.e2e


@pytest.mark.auth
@pytest.mark.skip_ci  # The legacy source stack predates server-side session revocation.
@allure.title("Выход закрывает только текущую сессию")
def test_logout_revokes_only_current_session(api, regular_user):
    password = regular_user.password
    if password is None:
        pytest.fail("В фикстуре нет пароля для повторного входа")

    with report.step("Открываем вторую сессию того же аккаунта"):
        current = api.login(regular_user.email, password)
        asserts.is_true(current.token != regular_user.token, "Вход выдал новую сессию")
        for session in (regular_user, current):
            asserts.equal(api.current_user_id(session), regular_user.user_id, "Профиль доступен в обеих сессиях")

    with report.step("Выходим из второй сессии"):
        asserts.is_true(api.logout(current), "Gateway подтвердил выход")
        with pytest.raises(HttpError) as denied:
            api.current_user_id(current)
        asserts.equal(
            denied.value.response,
            {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]},
            "Отозванная сессия больше не открывает профиль",
        )

    with report.step("Первая сессия остается действующей"):
        asserts.equal(api.current_user_id(regular_user), regular_user.user_id, "Первая сессия не отозвана")


@pytest.mark.auth
@pytest.mark.skipif(os.getenv("GRADED_E2E") != "1", reason="Нужен изолированный контур cookie-сессий")
@allure.title("Cookie-сессия восстанавливается после потери access cookie и закрывается при выходе")
def test_cookie_session_refresh_and_logout(api, regular_user):
    password = regular_user.password
    if password is None:
        pytest.fail("В фикстуре нет пароля для повторного входа")

    with api.cookie_session() as session:
        with report.step("Входим с адреса Gateway и открываем профиль по cookie"):
            asserts.equal(session.login(regular_user.email, password), regular_user.user_id, "Вошли в свой аккаунт")
            asserts.is_true(session.has_http_only_lax_cookies(), "Обе cookie используют HttpOnly и SameSite=Lax")
            asserts.equal(session.current_user_id(), regular_user.user_id, "Профиль доступен без Bearer-токена")

        with report.step("Восстанавливаем сессию, когда access cookie больше нет"):
            asserts.is_true(session.restore_from_refresh_cookie(), "Выдана новая пара cookie, ответ содержит срок")
            asserts.is_true(session.has_http_only_lax_cookies(), "Атрибуты новых cookie не изменились")
            asserts.equal(session.current_user_id(), regular_user.user_id, "Открывается тот же профиль")

        with report.step("После выхода в клиенте нет сессионных cookie"):
            asserts.is_true(session.logout(), "Gateway подтвердил выход")
            asserts.is_false(session.has_session_cookie(), "Обе cookie очищены")
            with pytest.raises(HttpError) as denied:
                session.current_user_id()
            asserts.equal(denied.value.response, {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]},
                          "Профиль недоступен, ошибка не раскрывает детали")

    asserts.equal(api.current_user_id(regular_user), regular_user.user_id, "Отдельная сессия не закрылась")


@pytest.mark.tasks
@pytest.mark.progress
@allure.title("Два студента видят только свои решения одной задачи")
def test_submission_access_is_scoped_to_student(api, admin, regular_user, scenario_data):
    with report.step("Публикуем задачу и сохраняем два ответа от разных студентов"):
        other_student = scenario_data.user()
        topic_id = scenario_data.topic(admin, "Доступ к решению")
        task = scenario_data.task(
            admin,
            title="Проверка доступа к решению",
            statement="Сколько будет 2 + 2?",
            options=[("4", True), ("5", False)],
            topic_id=topic_id,
        )
        api.change_task_status(admin, task.id, "published")
        right = next(option for option in task.options if option.isCorrect)
        wrong = next(option for option in task.options if not option.isCorrect)
        first = api.submit_answer(regular_user, task.id, task.taskVersionId, [right.id])
        second = api.submit_answer(other_student, task.id, task.taskVersionId, [wrong.id])
        asserts.not_equal(first.id, second.id, "Студенты получили разные решения")

    for student, own, foreign, verdict in (
        (regular_user, first, second, "accepted"),
        (other_student, second, first, "wrong_answer"),
    ):
        with report.step("Студент видит свой результат и свое решение в истории"):
            result = api.get_submission(student, own.id)
            asserts.equal(result.id, own.id, "Результат принадлежит студенту")
            asserts.equal(result.verdict, verdict, "Результат соответствует ответу")
            ids = [item["id"] for item in api.my_submissions(student, task.id)]
            asserts.equal(ids, [own.id], "История не содержит чужое решение")

        with report.step("Чужое решение недоступно по ID"):
            with pytest.raises(HttpError) as denied:
                api.get_submission(student, foreign.id)
            asserts.equal(
                denied.value.response,
                {"errors": [{"extensions": {"code": "PERMISSION_DENIED"}}]},
                "Gateway отклонил чтение чужого решения",
            )


def _expect_hidden(read: Callable[[], object], message: str) -> None:
    with pytest.raises(HttpError) as denied:
        read()
    asserts.equal(denied.value.response, {"errors": [{"extensions": {"code": "NOT_FOUND"}}]}, message)


@pytest.mark.skipif(os.getenv("GRADED_E2E") != "1", reason="Requires the dedicated graded Compose stack")
@allure.title("Общая ссылка на учебный план не раскрывает отметки автора")
def test_saved_plans_keep_owner_progress_private(api, regular_user, scenario_data):
    author = regular_user
    reader = scenario_data.user()
    with report.step("Создаем по одному личному плану для двух студентов"):
        author_id = seed_saved_plan(author, f"fixture-private-plan-{generate.uuid4()}")
        reader_id = seed_saved_plan(reader, f"fixture-private-plan-{generate.uuid4()}")
        for actor, plan_id in ((author, author_id), (reader, reader_id)):
            plans = api.learning.list_saved(actor)
            asserts.equal([(p.id, p.isOwner, p.public) for p in plans], [(plan_id, True, False)], "Виден свой план")

    with report.step("Автор отмечает материал пройденным и открывает план по ссылке"):
        plan = api.learning.saved(author, author_id)
        completed = api.learning.mark_material(author, plan.id, plan.revision, material_id=MATERIAL_ID, status="DONE")
        published = api.learning.set_public(author, completed.id, completed.revision, public=True)
        asserts.is_true(published.public, "Общая ссылка открыта")
        asserts.equal(published.materials[0].status, "DONE", "Отметка сохранена у автора")

    with report.step("Читатель открывает общую ссылку без прогресса автора"):
        shared = api.learning.saved(reader, published.id)
        asserts.equal(shared.id, published.id, "По ссылке открылся опубликованный план")
        asserts.is_false(shared.isOwner or shared.progressAvailable, "Личный прогресс автора недоступен")
        asserts.equal([(m.id, m.status) for m in shared.materials], [(MATERIAL_ID, "TODO")], "Шаг без отметки автора")
        asserts.equal([p.id for p in api.learning.list_saved(reader)], [reader_id], "Чужой план не попал в личный список")

    with report.step("Автор выключает общий доступ"):
        api.learning.set_public(author, published.id, published.revision, public=False)
        _expect_hidden(lambda: api.learning.saved(reader, published.id), "Прежняя ссылка больше не открывается")
        own = api.learning.saved(author, author_id)
        asserts.equal(own.materials[0].status, "DONE", "В личном плане отметка сохранилась")


def _blank_pdf(width: int) -> bytes:
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} 72] /Resources << >> >>".encode(),
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, fields in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + fields + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 4\n0000000000 65535 f \n")
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


@pytest.mark.skipif(os.getenv("GRADED_E2E") != "1", reason="Нужен изолированный стенд с Media и ClamAV")
@allure.title("Приватные вложения видны в списке владельца и скачиваются без изменений")
def test_private_attachments_are_listed_and_downloaded_by_owner(api, regular_user, scenario_data):
    owners = (regular_user, scenario_data.user())
    files = []
    with report.step("Два студента загружают разные приватные PDF"):
        for actor, width in zip(owners, (72, 144), strict=True):
            content = _blank_pdf(width)
            uploaded = api.media.upload_attachment(actor, f"fixture-private-media-{generate.uuid4()}.pdf", content)
            files.append((actor, uploaded.id, content))

    with report.step("Оба вложения проходят проверку и появляются в личных списках"):
        for actor, file_id, content in files:
            def settled(actor=actor, file_id=file_id):
                current = api.media.file(actor, file_id)
                return current if current.status in {"ready", "rejected", "deleted"} else None

            current = asserts.wait(settled, timeout=30, message="Вложение не вышло из обработки")
            asserts.equal(current.status, "ready", "Вложение готово")
            asserts.equal(current.sizeBytes, len(content), "Размер вложения сохранился")
            asserts.is_false(bool(current.publicUrl), "У вложения нет открытой ссылки")
            listed = [(item.id, item.ownerUserId, item.visibility) for item in api.media.my_files(actor)]
            asserts.equal(listed, [(file_id, actor.user_id, "private")], "В личном списке только свой файл")

    with report.step("Каждый студент скачивает свой исходный файл"):
        for actor, file_id, content in files:
            asserts.is_true(api.media.matches_original(actor, file_id, content), "Байты PDF не изменились")


@pytest.mark.skipif(os.getenv("GRADED_E2E") != "1", reason="Нужен изолированный контур Content")
@allure.title("Автор видит историю ревью, черновики остаются в личных каталогах")
def test_first_review_keeps_drafts_in_owner_catalog(api, admin, regular_user, scenario_data):
    author, reader = regular_user, scenario_data.user()
    topic_id = scenario_data.topic(admin, "Очереди и стеки")
    private_source = f"# Очереди\n\nfixture-private-draft-{generate.uuid4()}"

    with report.step("Два автора создают собственные черновики"):
        draft = api.materials.create_draft(
            author, title="Очереди", slug=f"draft-{generate.uuid4()}", source="# Очереди", topic_ids=[topic_id],
        )
        other = api.materials.create_draft(
            reader, title="Стеки", slug=f"draft-{generate.uuid4()}", source="# Стеки", topic_ids=[topic_id],
        )
        if draft.revision is None:
            pytest.fail("Черновик создан без начальной ревизии")
        initial = draft.revision
        saved = api.materials.save_draft(
            author, material_id=draft.id, expected_revision_id=initial.id, source=private_source,
        )

    with report.step("Автор листает историю черновика"):
        latest = api.materials.revisions(author, draft.id, limit=1)
        asserts.equal([item.id for item in latest.items], [saved.id], "В первой странице новая ревизия")
        asserts.equal(latest.nextBeforeRevision, saved.number, "Курсор ведет к предыдущей ревизии")
        older = api.materials.revisions(author, draft.id, limit=1, before=latest.nextBeforeRevision)
        asserts.equal([item.id for item in older.items], [initial.id], "Во второй странице начальная ревизия")
        asserts.equal(older.nextBeforeRevision, None, "История закончилась")

    with report.step("Автор отправляет сохраненную ревизию на первое ревью"):
        proposal = api.materials.submit_publication(author, material_id=draft.id, expected_revision_id=saved.id)
        own = api.materials.change(author, proposal.id)
        asserts.equal((own.authorId, own.materialId, own.baseRevisionId, own.status),
                      (author.user_id, draft.id, saved.id, "open"), "Заявка на ревью привязана к автору и ревизии")
        asserts.is_true(own.head.source == private_source, "В заявке зафиксирован сохраненный текст")
        history = api.materials.change_history(author, proposal.id)
        asserts.equal([(item.id, item.baseRevisionId) for item in history.items],
                      [(proposal.head.id, saved.id)], "История заявки ссылается на зафиксированную ревизию")

    with report.step("До одобрения каждый видит только свой черновик"):
        for actor, material in ((author, draft), (reader, other)):
            listed = api.materials.catalog(actor, topic_id=topic_id)
            asserts.equal([(item.id, item.authorId, item.status) for item in listed.items],
                          [(material.id, actor.user_id, "draft")], "В каталоге только свой черновик")
            published = api.materials.catalog(actor, topic_id=topic_id, status="published")
            asserts.is_empty(published.items, "В списке опубликованного нет черновиков")


@pytest.mark.skipif(
    os.getenv("OVM_E2E_ISOLATED_STACK") != "1",
    reason="Черновики без удаления через Gateway оставляем только в одноразовом стеке",
)
@allure.title("Другой пользователь не видит черновик, его текст и историю")
def test_unpublished_draft_is_visible_only_to_author(api, regular_user, scenario_data):
    author = regular_user
    reader = scenario_data.user()
    slug = f"e2e-draft-{generate.uuid4()}"
    private_source = f"# Черновик\n\nfixture-private-draft-{generate.uuid4()}"
    with report.step("Автор создает черновик и сохраняет новую ревизию"):
        draft = api.materials.create_draft(author, title="Черновик про очереди", slug=slug, source="# Очередь")
        if draft.revision is None:
            pytest.fail("Черновик создан без ревизии")
        initial_id = draft.revision.id
        saved = api.materials.save_draft(
            author, material_id=draft.id, expected_revision_id=initial_id, source=private_source,
        )
        asserts.not_equal(saved.id, initial_id, "Сохранена новая ревизия")

    with report.step("Автор видит свой черновик и обе его ревизии"):
        own = api.materials.detail(author, draft.id)
        if own is None or own.revision is None:
            pytest.fail("Автор не получил черновик с текстом")
        asserts.equal(own.status, "draft", "Материал остался черновиком")
        asserts.equal(own.revision.id, saved.id, "Открылась текущая ревизия")
        asserts.is_true(own.revision.source == private_source, "Автору доступен сохраненный текст")
        history = api.materials.revisions(author, draft.id)
        asserts.equal([revision.id for revision in history.items], [saved.id, initial_id], "В истории обе ревизии")
        own_catalog = api.materials.catalog(author, author_id=author.user_id, status="draft")
        asserts.equal([item.id for item in own_catalog.items], [draft.id], "Черновик есть в каталоге автора")

    with report.step("Публичная карточка и история черновика недоступны читателю"):
        _expect_hidden(lambda: api.materials.detail(author, draft.id, published=True), "Черновик не опубликован")
        _expect_hidden(lambda: api.materials.detail(reader, draft.id), "Текст скрыт от другого пользователя")
        _expect_hidden(lambda: api.materials.revisions(reader, draft.id), "История скрыта от другого пользователя")
        reader_catalog = api.materials.catalog(reader, author_id=author.user_id, status="draft")
        asserts.is_empty(reader_catalog.items, "Чужой черновик не попал в каталог")
