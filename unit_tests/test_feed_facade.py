from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

from src.api.feed import FeedGateway


def test_feed_uses_the_authenticated_gateway_and_hides_response_bodies():
    item = {
        "id": str(UUID(int=1)),
        "kind": "task_published",
        "href": "/tasks/fixture",
        "occurredAt": "2026-12-01T12:00:00Z",
    }
    gql = Mock()
    gql.execute.return_value = {"feed": {"items": [item], "limit": 50, "offset": 100}}
    result = FeedGateway(gql).page(SimpleNamespace(token="fixture-only"), offset=100)
    assert result.items[0].model_dump() == item
    assert gql.execute.call_args.args[2] == {"pagination": {"limit": 50, "offset": 100}}
    assert gql.execute.call_args.kwargs == {"token": "fixture-only", "capture_body": False}
