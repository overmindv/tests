from __future__ import annotations

import os
from datetime import datetime

from src.api.graphql_client import GraphQLClient

_ORIGIN = "http://browser-gateway:8081"
_ME_QUERY = "query CookieMe { me { id } }"
_ACCESS = "ovm_session"
_REFRESH = "ovm_refresh"
_COOKIE_NAMES = {_ACCESS, _REFRESH}


class CookieSession:
    def __init__(self, gateway_url: str) -> None:
        if os.getenv("GRADED_E2E") != "1" or gateway_url != "http://api-gateway:8081":
            raise RuntimeError("Cookie sessions require the isolated graded stack")
        self._graphql = GraphQLClient(base_url=_ORIGIN)
        self._graphql.session.trust_env = False
        self._graphql.session.headers["Origin"] = _ORIGIN

    def __enter__(self) -> CookieSession:
        return self

    def __exit__(self, *_exc) -> None:
        self._graphql.session.close()

    def login(self, email: str, password: str) -> str:
        data = self._graphql.execute(
            "CookieLogin",
            "mutation CookieLogin($input: LoginInput!) { login(input: $input) { user { id } } }",
            {"input": {"email": email, "password": password, "refreshSession": True}},
            capture_body=False,
        )
        return data["login"]["user"]["id"]

    def current_user_id(self) -> str:
        data = self._graphql.execute("CookieMe", _ME_QUERY, capture_body=False)
        return data["me"]["id"]

    def has_neutral_sign_out_error(self) -> bool:
        return self._graphql.has_neutral_error(
            "SignedOutMe", _ME_QUERY, field="me", code="UNAUTHENTICATED", message="Не удалось выполнить действие.",
        )

    def has_http_only_lax_cookies(self) -> bool:
        cookies = tuple(self._graphql.session.cookies)
        return (
            len(cookies) == len(_COOKIE_NAMES)
            and {cookie.name for cookie in cookies} == _COOKIE_NAMES
            and all(
                cookie.has_nonstandard_attr("HttpOnly")
                and cookie.get_nonstandard_attr("SameSite") == "Lax"
                and cookie.path == "/"
                for cookie in cookies
            )
        )

    def restore_from_refresh_cookie(self) -> bool:
        jar = self._graphql.session.cookies
        before = jar.get_dict()
        if before.keys() != _COOKIE_NAMES:
            return False
        for cookie in tuple(jar):
            if cookie.name == _ACCESS:
                jar.clear(cookie.domain, cookie.path, cookie.name)
        data = self._graphql.execute(
            "CookieRefresh", "mutation CookieRefresh { refreshSession }", capture_body=False,
        )
        try:
            expiry = datetime.fromisoformat(data.get("refreshSession"))
        except (TypeError, ValueError):
            return False
        after = jar.get_dict()
        return (
            expiry.tzinfo is not None
            and after.keys() == _COOKIE_NAMES
            and all(after[name] and after[name] != before[name] for name in _COOKIE_NAMES)
        )

    def logout(self) -> bool:
        data = self._graphql.execute("CookieLogout", "mutation CookieLogout { logout }", capture_body=False)
        return data["logout"]

    def has_session_cookie(self) -> bool:
        return any(cookie.name in _COOKIE_NAMES for cookie in self._graphql.session.cookies)
