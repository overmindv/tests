from __future__ import annotations

from unittest.mock import Mock
from uuid import UUID

import pytest
import yaml

from scripts.run_graded_e2e import sqlite_manifest, validate_stack
from src.api import saved_plan_fixture, suite_fixture
from src.api.gateway import AuthContext, Task

ADMIN = AuthContext(
    token="fixture-only",
    user_id=str(UUID(int=1)),
    email="grader@example.test",
    username="grader",
    is_superuser=True,
)
TASK = Task(
    id=str(UUID(int=2)),
    taskVersionId=str(UUID(int=3)),
    status="draft",
    versionNumber=1,
    title="Echo",
    taskType="programming",
    difficulty="easy",
)


@pytest.fixture
def model(tmp_path):
    return {
        "networks": {"default": {"internal": True}, "judge": {"internal": True}},
        "services": {
            "gojudge": {"privileged": True, "read_only": True, "networks": {"judge": {}}},
            "test": {
                "volumes": [
                    {
                        "type": "bind",
                        "target": "/evidence",
                        "source": str(tmp_path),
                        "bind": {"create_host_path": False},
                    },
                ]
            },
        },
    }


def test_stack_accepts_only_expected_local_artifact_mount(model, tmp_path):
    validate_stack(model, tmp_path)
    model["services"]["test"]["volumes"][0]["source"] = str(tmp_path.parent)
    with pytest.raises(RuntimeError, match="Unexpected mount"):
        validate_stack(model, tmp_path)


def test_stack_rejects_host_access_and_runtime_credentials(model, tmp_path):
    test = model["services"]["test"]
    test["ports"] = [{"published": "8081"}]
    with pytest.raises(RuntimeError, match="Unexpected host access"):
        validate_stack(model, tmp_path)
    del test["ports"]
    model["services"]["gojudge"]["environment"] = {"Unexpected": "<fixture>"}
    with pytest.raises(RuntimeError, match="Unsafe runtime configuration"):
        validate_stack(model, tmp_path)


def test_stack_rejects_non_isolated_network(model, tmp_path):
    model["networks"]["judge"]["internal"] = False
    with pytest.raises(RuntimeError, match="networks must be private"):
        validate_stack(model, tmp_path)


def test_stack_keeps_recommendations_credential_out_of_sandbox(model, tmp_path):
    model["services"]["sandbox"] = {"environment": {"RECOMMENDATIONS_SERVICE_TOKEN": "fixture-only"}}
    with pytest.raises(RuntimeError, match="Unexpected Recommendations credential"):
        validate_stack(model, tmp_path)


def test_stack_keeps_content_credential_on_gateway_and_content(model, tmp_path):
    environment = {"CONTENT_GRPC_SERVICE_TOKEN": "fixture-only"}
    for name in ("content", "api-gateway"):
        model["services"][name] = {"environment": environment}
    validate_stack(model, tmp_path)
    model["services"]["sandbox"] = {"environment": environment}
    with pytest.raises(RuntimeError, match="Unexpected Content credential"):
        validate_stack(model, tmp_path)


def test_worker_only_gets_inline_language_manifest(model, tmp_path):
    source = "sandbox-graded-languages"
    model["configs"] = {source: {"content": "schema_version: sandbox.languages.v1"}}
    model["services"]["sandbox"] = {
        "configs": [{"source": source, "target": "/etc/sandbox-graded-languages.yaml"}],
    }
    validate_stack(model, tmp_path)
    model["configs"][source]["file"] = "/host/config"
    with pytest.raises(RuntimeError, match="config must be inline"):
        validate_stack(model, tmp_path)
    del model["configs"][source]["file"]
    model["services"]["sandbox"]["configs"][0]["target"] = "/etc/sandbox-graded.yaml"
    with pytest.raises(RuntimeError, match="Unexpected config mount"):
        validate_stack(model, tmp_path)


def test_sqlite_manifest_enables_only_sqlite_in_a_copy(tmp_path):
    path = tmp_path / "languages.yaml"
    original = {
        "schema_version": "sandbox.languages.v1",
        "languages": [
            {"id": "python", "enabled": True},
            {"id": "sqlite", "enabled": False, "versions": [{"version": "3.46"}]},
            {"id": "swift", "enabled": False},
        ],
    }
    path.write_text(yaml.safe_dump(original), encoding="utf-8")
    actual = yaml.safe_load(sqlite_manifest(path))
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == original
    original["languages"][1]["enabled"] = True
    assert actual == original


def test_clamav_fixture_mount_stays_on_scanner(model, tmp_path):
    mount = {"source": "media-clamd-conf", "target": "/fixture/clamd.conf"}
    model["configs"] = {mount["source"]: {"content": "Foreground yes"}}
    model["services"]["clamav"] = {"configs": [mount]}
    validate_stack(model, tmp_path)
    model["services"]["sandbox"] = model["services"].pop("clamav")
    with pytest.raises(RuntimeError, match="Unexpected config mount"):
        validate_stack(model, tmp_path)


def test_suite_is_not_published_outside_grading_stack(monkeypatch):
    monkeypatch.setenv("GRADED_E2E", "1")
    monkeypatch.setattr(suite_fixture.config, "BASE_URL", "https://example.test")
    start = Mock()
    monkeypatch.setattr(suite_fixture.requests, "Session", start)
    with pytest.raises(RuntimeError, match="dedicated graded E2E"):
        suite_fixture.publish_suite(ADMIN, TASK, "sqlite", [])
    start.assert_not_called()


def test_saved_plan_seed_rejects_other_stacks(monkeypatch):
    monkeypatch.setenv("GRADED_E2E", "1")
    monkeypatch.setattr(saved_plan_fixture.config, "BASE_URL", "https://example.test")
    start = Mock()
    monkeypatch.setattr(saved_plan_fixture.requests, "Session", start)
    with pytest.raises(RuntimeError, match="dedicated graded E2E"):
        saved_plan_fixture.seed_saved_plan(ADMIN, "Fixture plan")
    start.assert_not_called()
