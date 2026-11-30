from unittest.mock import Mock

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
