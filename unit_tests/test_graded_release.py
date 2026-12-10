from __future__ import annotations

from unittest.mock import Mock
from xml.etree import ElementTree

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


SANDBOX_RECEIPT = {"project": PROJECT, "service": "sandbox", "image_id": WORKER["id"]}


def test_runtime_receipt_accepts_expected_container():
    expected = {"sandbox": WORKER}
    assert graded.verify_observed_images(PROJECT, expected, [SANDBOX_RECEIPT]) == expected


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([], id="missing"),
        pytest.param([SANDBOX_RECEIPT, SANDBOX_RECEIPT], id="duplicate"),
        pytest.param([SANDBOX_RECEIPT | {"project": "shared"}], id="wrong-project"),
        pytest.param([SANDBOX_RECEIPT | {"image_id": "sha256:" + "b" * 64}], id="wrong-image"),
    ],
)
def test_runtime_receipt_rejects_unexpected_containers(rows):
    with pytest.raises(RuntimeError):
        graded.verify_observed_images(PROJECT, {"sandbox": WORKER}, rows)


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


SECURITY_CASES = (
    "test_logout_revokes_only_current_session",
    "test_cookie_session_refresh_and_logout",
    "test_submission_access_is_scoped_to_student",
    "test_saved_plans_keep_owner_progress_private",
    "test_private_attachments_are_listed_and_downloaded_by_owner",
    "test_first_review_keeps_drafts_in_owner_catalog",
    "test_unpublished_draft_is_visible_only_to_author",
)


def test_published_release_requires_programming_and_security_scenarios(tmp_path):
    programming = (
        "test_samples_and_graded_on_the_real_judge[python]",
        "test_samples_and_graded_on_the_real_judge[go]",
        "test_python_dynamic_programming_upload",
    )
    expected = {name: f"tests/test_programming_flow.py::{name}" for name in programming}
    expected.update({name: f"tests/test_security_boundaries.py::{name}" for name in SECURITY_CASES})
    assert graded.release_scenarios() == expected

    suite = ElementTree.Element("testsuite")
    for name in expected:
        ElementTree.SubElement(suite, "testcase", name=name)
    raw = tmp_path / "release-junit.xml"
    ElementTree.ElementTree(suite).write(raw, encoding="utf-8")
    graded.verify_scenarios(raw, tuple(graded.release_scenarios()))


@pytest.mark.parametrize("name", SECURITY_CASES)
@pytest.mark.parametrize("outcome", ["missing", "skipped"])
def test_release_receipt_rejects_missing_or_skipped_security_case(tmp_path, name, outcome):
    suite = ElementTree.Element("testsuite")
    for case_name in graded.release_scenarios():
        if case_name == name and outcome == "missing":
            continue
        case = ElementTree.SubElement(suite, "testcase", name=case_name)
        if case_name == name:
            ElementTree.SubElement(case, outcome)
    raw = tmp_path / "release-junit.xml"
    ElementTree.ElementTree(suite).write(raw, encoding="utf-8")

    with pytest.raises(RuntimeError, match="did not all pass"):
        graded.verify_scenarios(raw, tuple(graded.release_scenarios()))
