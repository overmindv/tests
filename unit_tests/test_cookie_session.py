from unittest.mock import Mock
from uuid import uuid4

import pytest

from src import report
from src.api.cookie_session import CookieSession


@pytest.mark.parametrize(
    ("graded", "gateway_url"), (("0", "http://api-gateway:8081"), ("1", "https://stage.example.test")),
)
def test_cookie_session_requires_isolated_gateway(monkeypatch, graded, gateway_url):
    monkeypatch.setenv("GRADED_E2E", graded)
    with pytest.raises(RuntimeError, match="require the isolated graded stack"):
        CookieSession(gateway_url)


def test_cookie_login_uses_only_its_origin_and_does_not_attach_bodies(monkeypatch):
    monkeypatch.setenv("GRADED_E2E", "1")
    attach = Mock()
    monkeypatch.setattr(report, "attach_json", attach)
    with CookieSession("http://api-gateway:8081") as browser:
        session = browser._graphql.session
        response = Mock(status_code=200)
        response.json.return_value = {"data": {"login": {"user": {"id": "student"}}}}
        monkeypatch.setattr(session, "post", Mock(return_value=response))
        assert browser.login("student@example.test", "fixture-password") == "student"
        assert session.headers["Origin"] == "http://browser-gateway:8081"
        assert not session.trust_env
        assert "Authorization" not in session.post.call_args.kwargs["headers"]
        assert session.post.call_args.kwargs["json"]["variables"]["input"]["refreshSession"] is True
    attach.assert_not_called()


@pytest.mark.parametrize("variant", (
    "valid", "message", "error-field", "extension", "request-id", "invalid-request-id", "data", "extra-error", "status",
))
def test_sign_out_checks_wire_error_without_attaching_body(monkeypatch, variant):
    monkeypatch.setenv("GRADED_E2E", "1")
    request_id = str(uuid4())
    error = {
        "message": "Не удалось выполнить действие.",
        "path": ["me"],
        "extensions": {"code": "UNAUTHENTICATED", "request_id": request_id},
    }
    body = {"data": None, "errors": [error]}
    if variant == "message":
        error["message"] = "Private upstream detail"
    elif variant == "error-field":
        error["detail"] = "Private upstream detail"
    elif variant == "extension":
        error["extensions"]["debug"] = "Private upstream detail"
    elif variant == "request-id":
        error["extensions"]["request_id"] = str(uuid4())
    elif variant == "invalid-request-id":
        request_id = "not-a-request-id"
        error["extensions"]["request_id"] = request_id
    elif variant == "data":
        body["data"] = {"me": {"id": "private-profile"}}
    elif variant == "extra-error":
        body["errors"].append({"message": "Private upstream detail"})

    response = Mock(status_code=403 if variant == "status" else 200, headers={"X-Request-ID": request_id})
    response.json.return_value = body
    attach = Mock()
    monkeypatch.setattr(report, "attach_json", attach)
    with CookieSession("http://api-gateway:8081") as session:
        post = Mock(return_value=response)
        monkeypatch.setattr(session._graphql.session, "post", post)
        assert session.has_neutral_sign_out_error() is (variant == "valid")
        assert "Authorization" not in post.call_args.kwargs["headers"]
    attach.assert_not_called()
