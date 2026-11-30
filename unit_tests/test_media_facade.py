from unittest.mock import Mock

import pytest

from src.api.gateway import AuthContext
from src.api.media import MediaGateway, _fixture_url

OWNER = AuthContext(token="media-fixture", user_id="owner", email="owner@example.test", username="owner")


@pytest.mark.parametrize("base_url", ("http://localhost:8081", "https://stage.example.test"))
def test_media_upload_requires_graded_gateway(monkeypatch, base_url):
    monkeypatch.setenv("GRADED_E2E", "1")
    graphql = Mock(base_url=base_url)
    media = MediaGateway(graphql)
    with pytest.raises(RuntimeError, match="require the isolated graded stack"):
        media.upload_attachment(OWNER, "fixture.pdf", b"fixture")
    graphql.execute.assert_not_called()


@pytest.mark.parametrize(("url", "error"), (
    ("https://storage.example.test/media/test", "Unexpected URL"),
    ("http://minio:9000/suites/test", "Unexpected bucket"),
))
def test_media_download_uses_only_fixture_storage(url, error):
    with pytest.raises(RuntimeError, match=error):
        _fixture_url(url, "media")


def test_media_keeps_presigned_url_unchanged():
    url = "http://minio:9000/media/test?fixture=signature"
    assert _fixture_url(url, "media") == url
