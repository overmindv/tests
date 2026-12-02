import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.release_stack import fingerprint, release_features
from scripts.run_e2e import ai_profile, prepare_browser_fixture, write_private_fixture
from src.api.gateway import AuthContext


def test_replaces_existing_readable_fixture_with_private_file(tmp_path: Path):
    target = tmp_path / "browser.env"
    target.write_text("old")
    target.chmod(0o644)
    write_private_fixture(target, "synthetic-password")
    assert target.stat().st_mode & 0o777 == 0o600
    assert target.read_text() == "synthetic-password"


def test_replaces_symlink_without_writing_to_its_target(tmp_path: Path):
    original = tmp_path / "existing"
    original.write_text("untouched")
    target = tmp_path / "browser.env"
    target.symlink_to(original)
    write_private_fixture(target, "synthetic-password")
    assert original.read_text() == "untouched"
    assert not target.is_symlink()
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("value,expected", [("true", True), ("false", False)])
def test_browser_ai_profile_matches_the_verified_runtime_and_manifest(tmp_path, value, expected):
    manifest = {"plan": {"release": "fixture"}}
    published = tmp_path / "release.json"
    published.write_text(json.dumps(manifest))
    receipt = tmp_path / "observed-release.json"
    features = release_features({"recommendations": {"environment": {"AI_ENABLED": value}}})
    receipt.write_text(json.dumps({"manifest_sha256": fingerprint(manifest), "features": features}))
    assert ai_profile({}, receipt, published) is expected
    published.write_text(json.dumps({"different": "manifest"}))
    with pytest.raises(ValueError, match="does not match"):
        ai_profile({}, receipt, published)


@pytest.mark.parametrize("value", [None, "false", 0, {}, []])
def test_browser_ai_profile_does_not_infer_disabled_from_invalid_receipt(tmp_path, value):
    manifest = {"fixture": True}
    published = tmp_path / "release.json"
    published.write_text(json.dumps(manifest))
    receipt = tmp_path / "observed-release.json"
    receipt.write_text(json.dumps({"manifest_sha256": fingerprint(manifest), "features": {"ai_enabled": value}}))
    with pytest.raises(ValueError, match="explicit AI profile"):
        ai_profile({}, receipt, published)


@pytest.mark.parametrize("value", [None, "1", "FALSE", True, {}])
def test_runtime_profile_rejects_noncanonical_configuration(value):
    with pytest.raises(ValueError, match="canonical AI_ENABLED"):
        release_features({"recommendations": {"environment": {"AI_ENABLED": value}}})


def test_local_ai_profile_uses_env_before_file_and_requires_canonical_value(monkeypatch):
    monkeypatch.delenv("AI_ENABLED", raising=False)
    assert ai_profile({}, None, None) is False
    monkeypatch.setenv("AI_ENABLED", "true")
    assert ai_profile({"AI_ENABLED": "false"}, None, None) is True
    monkeypatch.setenv("AI_ENABLED", "invalid")
    with pytest.raises(ValueError, match="true or false"):
        ai_profile({}, None, None)


@pytest.mark.parametrize("missing", ["receipt", "manifest"])
def test_release_profile_requires_both_evidence_files(tmp_path, missing):
    receipt = None if missing == "receipt" else tmp_path / "observed.json"
    manifest = None if missing == "manifest" else tmp_path / "release.json"
    with pytest.raises(ValueError, match="provided together"):
        ai_profile({}, receipt, manifest)


@pytest.mark.parametrize("invalid", ["missing", "directory", "symlink", "oversized", "duplicate", "array"])
def test_release_profile_rejects_unsafe_or_ambiguous_evidence(tmp_path, invalid):
    published = tmp_path / "release.json"
    published.write_text("{}")
    receipt = tmp_path / "observed.json"
    if invalid == "directory":
        receipt.mkdir()
    elif invalid == "symlink":
        receipt.symlink_to(published)
    elif invalid == "oversized":
        receipt.write_bytes(b" " * (1024 * 1024 + 1))
    elif invalid == "duplicate":
        receipt.write_text('{"features":{},"features":{"ai_enabled":false}}')
    elif invalid == "array":
        receipt.write_text("[]")
    with pytest.raises(ValueError):
        ai_profile({}, receipt, published)


class BrowserAPI:
    user_id = "11111111-1111-4111-8111-111111111111"
    topic_id = "22222222-2222-4222-8222-222222222222"
    task_id = "33333333-3333-4333-8333-333333333333"

    def __init__(self, *, reject_publication=False):
        self.deleted = []
        self.reject_publication = reject_publication

    def register(self, email, password, username):
        return AuthContext("student-fixture", self.user_id, email, username, password=password)

    def login(self, email, password):
        return AuthContext("admin-fixture", "44444444-4444-4444-8444-444444444444", email, "admin", is_superuser=True)

    def create_topic(self, actor, title):
        return {"id": self.topic_id, "title": title}

    def create_task(self, actor, **fields):
        assert fields["topic_id"] == self.topic_id
        return SimpleNamespace(id=self.task_id)

    def change_task_status(self, actor, task_id, status):
        if self.reject_publication:
            raise RuntimeError("Fixture publication refused")
        return {"status": status}

    def delete_task(self, actor, task_id):
        self.deleted.append(("task", task_id))
        return True

    def delete_topic(self, actor, topic_id):
        self.deleted.append(("topic", topic_id))
        return True

    def delete_user(self, actor, user_id):
        self.deleted.append(("user", user_id))
        return True


def test_browser_fixture_has_canonical_topic_and_cleans_only_its_resources():
    api = BrowserAPI()
    infra = {"BOOTSTRAP_SUPERUSER_EMAIL": "admin@example.test", "BOOTSTRAP_SUPERUSER_PASSWORD": "fixture-password"}
    with ExitStack() as cleanup:
        fixture, secrets = prepare_browser_fixture(api, infra, cleanup, ai_enabled=False)
        assert fixture["SIM_TOPIC_ID"] == api.topic_id
        assert fixture["SIM_TASK_ID"] == api.task_id
        assert fixture["SIM_AI_PLAN_ENABLED"] == "false"
        assert fixture["SIM_STUDENT_PASSWORD"] in secrets
        assert not api.deleted
    assert api.deleted == [("task", api.task_id), ("topic", api.topic_id), ("user", api.user_id)]


def test_browser_fixture_cleans_created_data_when_publication_fails():
    api = BrowserAPI(reject_publication=True)
    infra = {"BOOTSTRAP_SUPERUSER_EMAIL": "admin@example.test", "BOOTSTRAP_SUPERUSER_PASSWORD": "fixture-password"}
    with pytest.raises(RuntimeError, match="publication refused"), ExitStack() as cleanup:
        prepare_browser_fixture(api, infra, cleanup, ai_enabled=False)
    assert api.deleted == [("task", api.task_id), ("topic", api.topic_id), ("user", api.user_id)]
