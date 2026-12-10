from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from src.api.gateway import AuthContext
    from src.api.graphql_client import GraphQLClient

RatingMode = Literal["TOTAL", "LEARNING", "CONTRIBUTION"]


class _RatingResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True, extra="forbid")


class RatingBalance(_RatingResponse):
    total: int
    learning: int
    contribution: int


class LeaderboardEntry(_RatingResponse):
    userId: str
    displayName: str
    points: int


class LeaderboardPage(_RatingResponse):
    entries: list[LeaderboardEntry]
    nextCursor: str | None


class ScoreEntry(_RatingResponse):
    id: str
    track: Literal["LEARNING", "CONTRIBUTION"]
    reason: str
    points: int
    occurredAt: str


class ScoreHistoryPage(_RatingResponse):
    entries: list[ScoreEntry]
    nextCursor: str | None


class RatingGateway:
    def __init__(self, gql: GraphQLClient) -> None:
        self._gql = gql

    def set_visibility(self, actor: AuthContext, *, visible: bool) -> bool:
        data = self._gql.execute(
            "SetMyRatingVisibility",
            "mutation SetMyRatingVisibility($visible: Boolean!) { setMyRatingVisibility(visible: $visible) }",
            {"visible": visible},
            token=actor.token,
            capture_body=False,
        )
        return data["setMyRatingVisibility"]

    def leaderboard(self, *, mode: RatingMode = "TOTAL", limit: int = 20, cursor: str | None = None) -> LeaderboardPage:
        data = self._gql.execute(
            "Leaderboard",
            "query Leaderboard($mode: RatingMode!, $limit: Int!, $cursor: String) {"
            " leaderboard(mode: $mode, limit: $limit, cursor: $cursor) { entries { userId displayName points } nextCursor } }",
            {"mode": mode, "limit": limit, "cursor": cursor},
            capture_body=False,
        )
        return LeaderboardPage.model_validate(data["leaderboard"])

    def balance(self, actor: AuthContext) -> RatingBalance:
        data = self._gql.execute(
            "MyRating",
            "query MyRating { myRating { total learning contribution } }",
            token=actor.token,
            capture_body=False,
        )
        return RatingBalance.model_validate(data["myRating"])

    def history(self, actor: AuthContext, *, limit: int = 20, cursor: str | None = None) -> ScoreHistoryPage:
        data = self._gql.execute(
            "ScoreHistory",
            "query ScoreHistory($limit: Int!, $cursor: String) {"
            " scoreHistory(limit: $limit, cursor: $cursor) { entries { id track reason points occurredAt } nextCursor } }",
            {"limit": limit, "cursor": cursor},
            token=actor.token,
            capture_body=False,
        )
        return ScoreHistoryPage.model_validate(data["scoreHistory"])
