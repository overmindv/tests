from __future__ import annotations

from unittest.mock import Mock

import pytest

from scripts import graded_release as graded

PROJECT = "ovm-graded-0123456789abcdef"
WORKER = {"image": "fixture-image", "id": "sha256:" + "a" * 64}


def test_migrations_and_fixture_jobs_use_pinned_release_roles():
    release = Mock()
    release.reference.side_effect = lambda role: f"fixture/{role}@sha256:" + "a" * 64
    services = graded.service_overrides(release)

    assert services["tasks"] == services["tasks-migrate"]
    assert services["api-gateway"] == services["browser-gateway"]
    assert services["gojudge"] == services["gojudge-compiler"]
    assert services["tasks-db"] == services["users-db"]
    assert services["minio"] == services["suite-bucket"] == services["media-buckets"]
    assert services["kafka"] == services["kafka-topics"]
    assert all(item["platform"] == "linux/amd64" and item["pull_policy"] == "never" for item in services.values())
    assert "test" not in services


@pytest.mark.parametrize(
    "drift",
    [{"image": "replacement"}, {"build": {}}, {"pull_policy": "always"}, {"platform": "linux/arm64"}],
)
def test_release_config_rejects_image_drift(drift):
    spec = {"image": "fixture", "platform": "linux/amd64", "pull_policy": "never"}
    graded.validate_release_stack({"sandbox": spec, "test": {}}, {"sandbox": spec})
    with pytest.raises(RuntimeError, match="image configuration changed"):
        graded.validate_release_stack({"sandbox": spec | drift, "test": {}}, {"sandbox": spec})


def test_unpinned_service_is_rejected():
    with pytest.raises(RuntimeError, match="Unexpected services"):
        graded.validate_release_stack({"sandbox": {}, "unreviewed": {}, "test": {}}, {"sandbox": {}})


def test_runtime_receipt_requires_unique_expected_containers():
    expected = {"sandbox": WORKER}
    row = {"project": PROJECT, "service": "sandbox", "image_id": WORKER["id"]}
    assert graded.verify_observed_images(PROJECT, expected, [row]) == expected
    for rows in ([], [row, row], [row | {"project": "shared"}], [row | {"image_id": "sha256:" + "b" * 64}]):
        with pytest.raises(RuntimeError):
            graded.verify_observed_images(PROJECT, expected, rows)


def test_missing_release_image_is_not_replaced_or_rebuilt(monkeypatch):
    release = Mock()
    release.reference.side_effect = lambda role: f"fixture/{role}@sha256:" + "a" * 64
    docker = Mock(side_effect=[ValueError("not cached"), ValueError("pull denied")])
    inspect = Mock()
    monkeypatch.setattr(graded, "command", docker)
    monkeypatch.setattr(graded, "inspect_images", inspect)
    ref = release.reference("api-gateway")

    with pytest.raises(RuntimeError, match="Cannot pull graded release image for api-gateway"):
        graded.prepare_images(release)

    assert [call.args[0] for call in docker.call_args_list] == [
        ["docker", "image", "inspect", "--format", "{{.Id}}", ref],
        ["docker", "pull", "--platform", "linux/amd64", ref],
    ]
    inspect.assert_not_called()


@pytest.mark.parametrize("event", ["failure", "error", "skipped"])
def test_release_receipt_requires_passed_tests(tmp_path, event):
    raw = tmp_path / "release-junit.xml"
    raw.write_text(
        f'<testsuites><testsuite><testcase name="python"/><testcase name="go"><{event}/></testcase></testsuite>'
        "</testsuites>",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="did not all pass"):
        graded.verify_scenarios(raw, ("python", "go"))


def test_release_receipt_requires_both_languages(tmp_path):
    raw = tmp_path / "release-junit.xml"
    raw.write_text('<testsuite><testcase name="python"/><testcase name="go"/></testsuite>', encoding="utf-8")
    graded.verify_scenarios(raw, ("python", "go"))
    with pytest.raises(RuntimeError, match="did not all pass"):
        graded.verify_scenarios(raw, ("python", "go", "missing"))
