from __future__ import annotations

import os
from uuid import UUID

import requests

from src import asserts, generate
from src.api.gateway import AuthContext, ProgrammingLanguage, Task
from src.configuration import config

PUBLIC_INPUT = "sample-line\n"
SUITE_LIMITS = {
    "cpu_ms": 1000,
    "wall_ms": 1500,
    "memory_mb": 128,
    "pids": 16,
    "stdout_bytes": 256,
    "stderr_bytes": 256,
    "workspace_bytes": 4 << 20,
}
_TASKS = "http://tasks:8080/v1/admin"
_RUNTIMES = {"python": "3.12", "go": "1.26", "sqlite": "3.46"}


def _fixture_session(admin: AuthContext) -> requests.Session:
    # The suite API is internal; use it only from the dedicated Compose network.
    if os.environ.get("GRADED_E2E") != "1" or config.BASE_URL != "http://api-gateway:8081":
        raise RuntimeError("Suite fixtures require the dedicated graded E2E stack")
    if not admin.is_superuser:
        raise RuntimeError("Expected the fixture superuser")
    session = requests.Session()
    session.trust_env = False
    session.headers.update({"X-User-ID": str(UUID(admin.user_id)), "X-User-Roles": "superuser"})
    return session


def _request(session: requests.Session, method: str, path: str, expected: int, **kwargs) -> dict:
    response = session.request(method, f"{_TASKS}{path}", timeout=20, allow_redirects=False, **kwargs)
    if response.status_code != expected:
        raise RuntimeError(f"{method} {path} returned HTTP {response.status_code}, expected {expected}")
    return response.json()


def create_programming_draft(admin: AuthContext, topic_id: str, title: str, statement: str, cases: list[dict]) -> str:
    samples = [case for case in cases if not case.get("hidden", False)]
    if not samples:
        raise ValueError("A programming draft requires a public sample")
    with _fixture_session(admin) as session:
        draft = _request(
            session,
            "POST",
            "/tasks",
            201,
            json={
                "topic_id": str(UUID(topic_id)),
                "title": title,
                "statement": statement,
                "task_type": "programming",
                "difficulty": "easy",
                "examples": [{"input": sample["input"], "output": sample["output"]} for sample in samples],
                "source": {
                    "source_id": "graded-e2e",
                    "source_name": "Overmindv E2E",
                    "source_url": "https://example.test/graded-e2e",
                },
            },
        )
        return str(UUID(draft["id"]))


def publish_suite(admin: AuthContext, task: Task, language: ProgrammingLanguage, cases: list[dict]) -> str:
    if task.status != "draft" or task.versionNumber != 1:
        raise RuntimeError("Expected a new task")
    definition = {
        "language": language,
        "language_version": _RUNTIMES[language],
        "checker": "sqlite_rows" if language == "sqlite" else "trim_newlines",
        "limits": SUITE_LIMITS,
        "cases": cases,
    }
    with _fixture_session(admin) as session:
        draft = _request(
            session,
            "POST",
            f"/tasks/{UUID(task.id)}/suite-drafts",
            201,
            json={"base_version_id": str(UUID(task.taskVersionId)), "definition": definition},
        )
        published = _request(
            session,
            "POST",
            f"/suite-drafts/{UUID(draft['id'])}/publish",
            200,
            json={"revision": draft["revision"]},
        )
        return str(UUID(published["task_version_id"]))


def verify_reference(admin: AuthContext, task: Task, language: ProgrammingLanguage, source: str) -> None:
    with _fixture_session(admin) as session:
        submitted = _request(
            session,
            "POST",
            f"/tasks/{UUID(task.id)}/editorial-runs",
            202,
            json={
                "task_version_id": str(UUID(task.taskVersionId)),
                "idempotency_key": generate.uuid4(),
                "language": language,
                "source_code": source,
            },
        )
        run_id = UUID(submitted["id"])

        def completed():
            result = _request(session, "GET", f"/editorial-runs/{run_id}", 200)
            return result if result["status"] == "completed" else None

        result = asserts.wait(completed, timeout=120, interval=2, message="Редакционный запуск завершился")
        asserts.equal(result["verdict"], "accepted", "Эталон проходит закрытый набор")
