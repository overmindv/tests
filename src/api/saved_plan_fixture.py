from __future__ import annotations

import os
from uuid import UUID, uuid4

import requests

from src.api.gateway import AuthContext
from src.configuration import config

MATERIAL_ID = "e2e-reading"


def seed_saved_plan(owner: AuthContext, goal: str) -> str:
    if os.environ.get("GRADED_E2E") != "1" or config.BASE_URL != "http://api-gateway:8081":
        raise RuntimeError("Saved plan fixtures require the dedicated graded E2E stack")
    if owner.is_admin or owner.is_superuser or not owner.email.endswith("@example.test"):
        raise RuntimeError("Expected a fixture student")
    token = os.environ.get("RECOMMENDATIONS_SERVICE_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("Recommendations fixture credential is missing")

    plan_id = str(uuid4())
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(
            "http://recommendations:8080/v1/learning-plans",
            headers={"Authorization": f"Bearer {token}", "X-User-ID": str(UUID(owner.user_id))},
            json={
                "id": plan_id,
                "document": {
                    "goal": goal,
                    "minutes": 30,
                    "session_count": 1,
                    "topic_ids": [],
                    "tasks": [],
                    "materials": [{
                        "id": MATERIAL_ID,
                        "title": "Sorting notes",
                        "url": "https://example.test/notes",
                        "action": "Read",
                        "minutes": 15,
                        "status": "TODO",
                    }],
                },
            },
            timeout=10,
            allow_redirects=False,
        )
    if response.status_code != 200:
        raise RuntimeError(f"Saved plan fixture returned HTTP {response.status_code}")
    return plan_id
