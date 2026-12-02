import os
import sys
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest

from scripts import checked_output, run_e2e
from scripts.check_evidence import configured_secrets
from src.api import gateway, suite_fixture


def test_checked_output_keeps_safe_failure_output_and_exit_code(capfdbinary):
    code = "import sys; print('test started'); print('test failed', file=sys.stderr); sys.exit(3)"
    status = checked_output.run_checked_output([sys.executable, "-c", code], env=os.environ, secrets=[])
    captured = capfdbinary.readouterr()
    assert status == 3
    assert b"test started" in captured.out
    assert b"test failed" in captured.out


@pytest.mark.parametrize("kind", ("marker", "cookie", "configured-secret"))
def test_checked_output_does_not_print_private_stdout_or_stderr(capfdbinary, kind):
    value = uuid4().hex
    output = {"marker": f"fixture-private-suite-{value}", "cookie": f"ovm_refresh={value}", "configured-secret": value}[
        kind
    ]
    secrets = [value] if kind == "configured-secret" else []
    code = f"import sys; print('ready'); print({output!r}, file=sys.stderr)"
    with pytest.raises(RuntimeError, match="Evidence privacy check failed in test console") as exc:
        checked_output.run_checked_output([sys.executable, "-c", code], env=os.environ, secrets=secrets)
    assert capfdbinary.readouterr() == (b"", b"")
    assert value not in str(exc.value)


def test_checked_output_withholds_console_over_the_limit(capfdbinary, monkeypatch):
    monkeypatch.setattr(checked_output, "_MAX_OUTPUT_BYTES", 32)
    with pytest.raises(RuntimeError, match="Test console exceeded the output limit"):
        checked_output.run_checked_output(
            [sys.executable, "-c", "print('x' * 64)"],
            env=os.environ,
            secrets=[],
        )
    assert capfdbinary.readouterr() == (b"", b"")


def test_configured_secrets_only_selects_credentials():
    assert configured_secrets({"MEDIA_TOKEN": "synthetic-token", "API_PORT": "8081", "JWT_SECRET": None}) == [
        "synthetic-token",
    ]


@pytest.mark.parametrize("withheld", (False, True))
def test_release_runner_allows_upload_only_after_console_check(monkeypatch, tmp_path, withheld):
    output_path = tmp_path / "action-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_path))
    monkeypatch.setenv("BASE_URL", "http://example.test")
    monkeypatch.setenv("BOOTSTRAP_SUPERUSER_EMAIL", "unused@example.test")
    monkeypatch.setenv("BOOTSTRAP_SUPERUSER_PASSWORD", "unused")
    monkeypatch.setenv("OVM_E2E_ISOLATED_STACK", "1")
    monkeypatch.setenv("AI_ENABLED", "false")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(sys, "argv", ["run_e2e.py", "--infra-env", str(tmp_path / "infra.env")])
    monkeypatch.setattr(
        run_e2e,
        "dotenv_values",
        lambda _: {
            "SANDBOX_EXECUTOR_TYPE": "gojudge",
            "BOOTSTRAP_SUPERUSER_EMAIL": "grader@example.test",
            "BOOTSTRAP_SUPERUSER_PASSWORD": "fixture-admin",
            "MEDIA_TOKEN": "fixture-media-token",
        },
    )
    api = Mock()
    api.register.return_value = Mock(token="fixture-student-token", user_id="student")
    monkeypatch.setattr(gateway, "Gateway", lambda: api)

    def prepare_fixture(client, infra, cleanup, *, ai_enabled):
        assert client is api
        assert ai_enabled is False
        cleanup.callback(api.delete_user, api.register.return_value, "student")
        return {"SIM_AI_PLAN_ENABLED": "false"}, ["fixture-student-token"]

    monkeypatch.setattr(run_e2e, "prepare_browser_fixture", prepare_fixture)
    verify = Mock()
    monkeypatch.setattr(run_e2e, "verify_evidence", verify)
    failure = RuntimeError("Evidence privacy check failed in test console")
    run = Mock(side_effect=[0, failure] if withheld else [1, 0])
    monkeypatch.setattr(run_e2e, "run_checked_output", run)

    if withheld:
        with pytest.raises(RuntimeError, match="test console"):
            run_e2e.main()
        assert not output_path.exists()
        verify.assert_not_called()
    else:
        assert run_e2e.main() == 1
        assert output_path.read_text(encoding="utf-8") == "evidence_safe=true\n"
        verify.assert_called_once()
    assert run.call_count == 2
    assert "fixture-media-token" in run.call_args.kwargs["secrets"]
    api.delete_user.assert_called_once_with(api.register.return_value, "student")


def test_programming_draft_keeps_every_public_example_and_no_hidden_case(monkeypatch):
    task_id = "11111111-1111-4111-8111-111111111111"
    topic_id = "22222222-2222-4222-8222-222222222222"
    session = object()
    monkeypatch.setattr(suite_fixture, "_fixture_session", lambda admin: nullcontext(session))
    request = Mock(return_value={"id": task_id})
    monkeypatch.setattr(suite_fixture, "_request", request)
    cases = [
        {"input": "3 2", "output": "1", "hidden": False},
        {"input": "4 4", "output": "2", "hidden": False},
        {"input": "1 1", "output": "1", "hidden": False},
        {"input": "private-input", "output": "private-output", "hidden": True},
    ]
    assert suite_fixture.create_programming_draft(object(), topic_id, "Paths", "Count paths", cases) == task_id
    body = request.call_args.kwargs["json"]
    assert body["examples"] == [{"input": case["input"], "output": case["output"]} for case in cases[:3]]
    assert body["topic_id"] == topic_id
    assert body["source"]["source_url"] == "https://example.test/graded-e2e"
    assert "private-input" not in repr(body)


def test_hidden_only_draft_is_rejected_before_internal_session(monkeypatch):
    session = Mock()
    monkeypatch.setattr(suite_fixture, "_fixture_session", session)
    with pytest.raises(ValueError, match="public sample"):
        suite_fixture.create_programming_draft(
            object(),
            "unused",
            "Paths",
            "Count paths",
            [
                {"input": "private-input", "output": "private-output", "hidden": True},
            ],
        )
    session.assert_not_called()
