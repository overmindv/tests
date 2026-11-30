import json
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest
from requests import Response

from src import report
from src.api.gateway import AuthContext, Gateway
from src.api.graphql_client import GraphQLClient
from src.http_error import HttpError


def test_json_attachments_redact_nested_credentials_without_mutating_payload(monkeypatch):
    captured = []
    monkeypatch.setattr(report.allure, 'attach', lambda body, **kwargs: captured.append(body))
    payload = {'variables': {'input': {'password': 'private-password-unique'}},
               'data': {'login': {'token': 'private-token-unique', 'user': {'id': 'user-1'}}}}
    report.attach_json('graphql', payload)
    saved = json.loads(captured[0])
    assert saved['variables']['input']['password'] == '[REDACTED]'
    assert saved['data']['login']['token'] == '[REDACTED]'
    assert saved['data']['login']['user']['id'] == 'user-1'
    assert payload['data']['login']['token'] == 'private-token-unique'


def test_error_diagnostics_redact_credentials_and_reflections():
    report.redact({'password': 'reflected-private-password'})
    error = HttpError('Rejected reflected-private-password', response={
        'token': 'response-private-token',
        'errors': [{'message': 'bad reflected-private-password'}],
    })
    assert 'reflected-private-password' not in str(error)
    assert 'response-private-token' not in str(error)
    assert 'Rejected' in str(error)


def test_auth_context_repr_never_contains_password_or_token():
    context = AuthContext(token='context-private-token', user_id='id', email='test@example.test',
                          username='test', password='context-private-password')
    assert 'context-private-token' not in repr(context)
    assert 'context-private-password' not in repr(context)
    assert "user_id='id'" in repr(context)


def test_evidence_gate_rejects_leak_without_echoing_the_secret(tmp_path):
    from scripts.check_evidence import verify_evidence

    path = tmp_path / 'result.json'
    path.write_text('{"error": "artifact-private-password"}')
    with pytest.raises(RuntimeError) as error:
        verify_evidence([tmp_path], ['artifact-private-password'])
    assert 'artifact-private-password' not in str(error.value)
    path.write_text('{"error": "[REDACTED]"}')
    verify_evidence([tmp_path], ['artifact-private-password'])


def test_service_diagnostics_redact_generated_secrets_and_unknown_jwts():
    from scripts.capture_diagnostics import sanitize

    log = 'password=generated-private-password token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.ABCDEFGHIJKLMNOP'
    cleaned = sanitize(log, ['generated-private-password'])
    assert 'generated-private-password' not in cleaned
    assert 'eyJ' not in cleaned
    assert cleaned == 'password=[REDACTED] token=[REDACTED]'


@pytest.mark.parametrize("kind", ("suite", "plan", "draft", "media"))
def test_evidence_gate_rejects_private_fixture_marks(tmp_path, kind):
    from scripts.check_evidence import verify_evidence

    marker = f"fixture-private-{kind}-{uuid4().hex}"
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"message": marker}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="artifact contents") as exc:
        verify_evidence([tmp_path], [])
    assert marker not in str(exc.value)
    path.write_text(json.dumps({"message": f"fixture-public-{kind}-{uuid4().hex}"}), encoding="utf-8")
    verify_evidence([tmp_path], [])


def test_evidence_gate_does_not_expose_a_private_artifact_name(tmp_path):
    from scripts.check_evidence import verify_evidence

    marker = f"fixture-private-media-{uuid4().hex}"
    path = tmp_path / f"{marker}.pdf"
    path.write_bytes(b"")
    with pytest.raises(RuntimeError, match="artifact path") as exc:
        verify_evidence([tmp_path], [])
    assert marker not in str(exc.value)


def test_capture_diagnostics_does_not_save_private_fixture(monkeypatch, tmp_path):
    from scripts import capture_diagnostics

    marker = f"fixture-private-draft-{uuid4().hex}"
    infra_env = tmp_path / "infra.env"
    infra_env.touch()
    destination = tmp_path / "artifacts" / "diagnostics.txt"
    monkeypatch.setattr(sys, "argv", ["capture_diagnostics.py", "--infra-env", str(infra_env),
                                     "--output", str(destination)])
    result = Mock(stdout=marker, stderr="", returncode=0)
    monkeypatch.setattr(capture_diagnostics.subprocess, "run", Mock(return_value=result))
    with pytest.raises(RuntimeError, match="Evidence privacy check failed in diagnostics") as exc:
        capture_diagnostics.main()
    assert not destination.exists()
    assert marker not in str(exc.value)


@pytest.mark.parametrize("value", (
    "/media/test?X-Amz-Signature=<sig>",
    '{"x-amz-signature": "<sig>"}',
    '{"name": "X-Amz-Signature", "value": "<sig>"}',
))
def test_evidence_gate_rejects_presigned_s3_credentials(tmp_path, value):
    from scripts.check_evidence import verify_evidence

    path = tmp_path / "result.json"
    signature = "ab" * 32
    path.write_text(value.replace("<sig>", signature), encoding="utf-8")
    with pytest.raises(RuntimeError, match="Evidence privacy check failed") as exc:
        verify_evidence([path], [])
    assert signature not in str(exc.value)


def test_session_facade_does_not_attach_private_responses(monkeypatch):
    def respond(payload):
        response = Response()
        response.status_code = 200
        response._content = json.dumps(payload).encode()
        return response

    client = GraphQLClient(base_url="http://gateway.test")
    actor = AuthContext(
        token="fixture-session", user_id="student", email="student@example.test", username="student",
    )
    post = Mock(side_effect=[
        respond({"data": {"me": {"id": actor.user_id}}}),
        respond({"data": {"logout": True}}),
        respond({"errors": [{"extensions": {"code": "UNAUTHENTICATED"}, "message": "private upstream detail"}]}),
    ])
    attach = Mock()
    monkeypatch.setattr(client.session, "post", post)
    monkeypatch.setattr(report, "attach_json", attach)
    api = Gateway(client)

    assert api.current_user_id(actor) == actor.user_id
    assert api.logout(actor) is True
    with pytest.raises(HttpError) as denied:
        api.current_user_id(actor)

    assert denied.value.response == {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]}
    assert "private upstream detail" not in str(denied.value)
    assert all(call.kwargs["headers"]["Authorization"] == f"Bearer {actor.token}" for call in post.call_args_list)
    attach.assert_not_called()
