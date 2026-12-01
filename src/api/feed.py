from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from src.api.gateway import AuthContext
    from src.api.graphql_client import GraphQLClient


class FeedCard(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    id: str
    kind: str
    href: str
    occurredAt: str


class FeedPage(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)
    items: list[FeedCard]
    limit: int
    offset: int


class FeedGateway:
    def __init__(self, gql: GraphQLClient) -> None:
        self._gql = gql

    def page(self, actor: AuthContext, *, limit: int = 50, offset: int = 0) -> FeedPage:
        query = """query ActivityFeed($pagination: PaginationInput!) {
          feed(pagination: $pagination) { items { id kind href occurredAt } limit offset }
        }"""
        result = self._gql.execute(
            "ActivityFeed",
            query,
            {"pagination": {"limit": limit, "offset": offset}},
            token=actor.token,
            capture_body=False,
        )
        return FeedPage.model_validate(result["feed"])
