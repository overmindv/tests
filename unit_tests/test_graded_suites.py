from __future__ import annotations

from unittest.mock import Mock

import pytest

from scripts import graded_suites as suites
from scripts import run_graded_e2e as runner


@pytest.fixture
def fixture(tmp_path):
    for path in suites.SOURCE_PATHS:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('printf "%s" "$MINIO_ROOT_USER"\n' if path.endswith(".sh") else "{}\n", encoding="utf-8")
    credentials = {key: f"{i:040x}" for i, (_, _, _, key, _) in enumerate(suites._IDENTITIES, 101)}
    model = suites.prepare(tmp_path, credentials)
    model["networks"] = {name: {"internal": True} for name in ("default", "judge")}
    return model, credentials


def test_production_bootstrap_uses_pinned_configs_and_scoped_credentials(fixture, tmp_path):
    model, credentials = fixture
    suites.validate(model, tmp_path, credentials)
    runner.validate_stack(model, tmp_path, suite_files=suites.config_files(tmp_path))
    assert model["configs"]["graded-minio-init"]["file"] == str((tmp_path / suites.SOURCE_PATHS[0]).resolve())
    assert model["services"]["tasks"]["environment"]["TASKS_SUITE_S3_BUCKET"] == "sandbox-tests"
    assert model["services"]["sandbox"]["environment"]["SANDBOX_TESTS_KEY_PREFIX"] == "sandbox-tests/prod"
    for name in suites.CONFIGS:
        assert model["services"][name]["command"] == []
        assert model["services"][name]["read_only"] is True
    with pytest.raises(RuntimeError, match="config must be inline"):
        runner.validate_stack(model, tmp_path)


def test_bootstrap_uses_files_without_interpolating_the_script(fixture, tmp_path):
    _, credentials = fixture
    model = suites.prepare(tmp_path, credentials)
    assert model["configs"]["graded-minio-init"] == {"file": str((tmp_path / suites.SOURCE_PATHS[0]).resolve())}


def test_legacy_infra_requires_explicit_upgrade_for_production_suites(fixture, tmp_path):
    _, credentials = fixture
    (tmp_path / "deploy/minio/tests-writer.json").unlink()
    with pytest.raises(RuntimeError, match="suite writer policy"):
        suites.prepare(tmp_path, credentials)


@pytest.mark.parametrize("drift", ["shared", "short"])
def test_fixture_secrets_must_be_distinct_and_match_production_length(fixture, tmp_path, drift):
    _, credentials = fixture
    credentials["GRADED_S3_WRITER"] = credentials["GRADED_S3_READER"] if drift == "shared" else "fixture-only"
    with pytest.raises(RuntimeError, match="separate 40-character"):
        suites.prepare(tmp_path, credentials)


@pytest.mark.parametrize(
    "service,field,value",
    [
        ("tasks", "TASKS_SUITE_S3_BUCKET", "suites"),
        ("tasks", "TASKS_SUITE_S3_PREFIX", "graded"),
        ("tasks", "TASKS_SUITE_S3_ACCESS_KEY_ID", "fixture-root"),
        ("sandbox", "SANDBOX_TESTS_BUCKET", "suites"),
        ("sandbox", "SANDBOX_TESTS_KEY_PREFIX", "graded"),
        ("sandbox", "SANDBOX_TESTS_ENDPOINT", "http://foreign:9000"),
        ("sandbox", "SANDBOX_TESTS_ACCESS_KEY_ID", "ovm-suites-00000001"),
    ],
)
def test_production_suite_location_and_identities_cannot_drift(fixture, tmp_path, service, field, value):
    model, credentials = fixture
    model["services"][service]["environment"][field] = value
    with pytest.raises(RuntimeError, match="environment changed"):
        suites.validate(model, tmp_path, credentials)


@pytest.mark.parametrize("service", ["sandbox", "tasks", "media", "gojudge"])
@pytest.mark.parametrize("key", ["GRADED_S3_ROOT", "GRADED_S3_ARTIFACTS"])
def test_bootstrap_secrets_cannot_enter_service_environment(fixture, tmp_path, service, key):
    model, credentials = fixture
    model["services"].setdefault(service, {}).setdefault("environment", {})["UNEXPECTED"] = credentials[key]
    with pytest.raises(RuntimeError, match="Unexpected MinIO credential"):
        suites.validate(model, tmp_path, credentials)


def test_reader_and_writer_secrets_are_not_interchangeable(fixture, tmp_path):
    model, credentials = fixture
    model["services"]["sandbox"]["environment"]["UNEXPECTED"] = credentials["GRADED_S3_WRITER"]
    with pytest.raises(RuntimeError, match="Unexpected MinIO credential"):
        suites.validate(model, tmp_path, credentials)


def test_missing_credentials_are_rejected_even_without_secret_value(fixture, tmp_path):
    model, credentials = fixture
    model["services"]["gojudge"] = {"environment": {"MINIO_ROOT_PASSWORD": None}}
    with pytest.raises(RuntimeError, match="Unexpected MinIO credential"):
        suites.validate(model, tmp_path, credentials)


def test_bootstrap_must_run_twice_sequentially(fixture, tmp_path):
    model, credentials = fixture
    del model["services"]["suite-bucket"]["depends_on"]
    with pytest.raises(RuntimeError, match="sequentially"):
        suites.validate(model, tmp_path, credentials)


@pytest.mark.parametrize("field,value", [("read_only", False), ("command", ["true"]), ("entrypoint", ["/bin/true"])])
def test_bootstrap_cannot_skip_pinned_script_or_write_to_root(fixture, tmp_path, field, value):
    model, credentials = fixture
    model["services"]["media-buckets"][field] = value
    with pytest.raises(RuntimeError, match="pinned bootstrap"):
        suites.validate(model, tmp_path, credentials)


def test_policy_source_and_complete_mount_list_are_verified(fixture, tmp_path):
    model, credentials = fixture
    source = "graded-minio-writer"
    original = model["configs"][source]
    model["configs"][source] = {"content": "unexpected"}
    with pytest.raises(RuntimeError, match="pinned Infra source"):
        suites.validate(model, tmp_path, credentials)
    model["configs"][source] = original
    model["services"]["media-buckets"]["configs"].pop()
    with pytest.raises(RuntimeError, match="all pinned configs"):
        suites.validate(model, tmp_path, credentials)


def test_production_configs_cannot_move_to_runtime_or_host_files(fixture, tmp_path):
    model, _ = fixture
    source = "graded-minio-writer"
    model["services"]["gojudge"] = {
        "privileged": True,
        "read_only": True,
        "networks": {"judge": {}},
        "configs": [{"source": source, "target": "/app/minio/tests-writer.json"}],
    }
    with pytest.raises(RuntimeError, match="Unexpected config mount"):
        runner.validate_stack(model, tmp_path, suite_files=suites.config_files(tmp_path))
    del model["services"]["gojudge"]
    model["configs"][source] = {"file": "/host/policy.json"}
    with pytest.raises(RuntimeError, match="Unexpected MinIO fixture config file"):
        runner.validate_stack(model, tmp_path, suite_files=suites.config_files(tmp_path))


def test_production_suites_require_published_release_before_docker_access(monkeypatch):
    monkeypatch.setattr("sys.argv", ["run_graded_e2e.py", "--production-suites"])
    docker = Mock()
    monkeypatch.setattr(runner, "require_local_docker", docker)
    with pytest.raises(SystemExit) as result:
        runner.main()
    assert result.value.code == 2
    docker.assert_not_called()
