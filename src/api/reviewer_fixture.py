"""Подготовка права рецензирования на отдельную тестовую тему."""

from __future__ import annotations

import os
from urllib.parse import urlsplit
from uuid import UUID

import requests

from src import report
from src.api.gateway import AuthContext


def set_review_grant(admin: AuthContext, topic_id: str, user_id: str, *, enabled: bool) -> None:
    origin = urlsplit(os.environ.get("REVIEW_FIXTURE_USERS_URL", "http://127.0.0.1:18084"))
    if (
        os.environ.get("OVM_E2E_ISOLATED_STACK") != "1"
        or not admin.is_superuser
        or origin.scheme != "http"
        or origin.hostname not in {"127.0.0.1", "users"}
        or origin.username
        or origin.path
        or origin.query
        or origin.fragment
    ):
        raise RuntimeError("Reviewer fixtures require a dedicated Compose stack and its superuser")
    route = f"{origin.geturl()}/internal/review-grants/{UUID(topic_id)}/{UUID(user_id)}"
    method = "PUT" if enabled else "DELETE"
    with (
        report.step("Настраиваем доступ тестового рецензента к теме {topic}", topic=topic_id),
        requests.Session() as session,
    ):
        session.trust_env = False
        response = session.request(
            method,
            route,
            headers={"Authorization": f"Bearer {admin.token}"},
            json={"reason": "editorial_assignment" if enabled else "assignment_ended"},
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code != 204:
            raise RuntimeError(f"Reviewer fixture returned HTTP {response.status_code}")
