from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from src.api.gateway import AuthContext
    from src.api.graphql_client import GraphQLClient


class CatalogResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class LearningMetadata(CatalogResponse):
    estimatedMinutes: int | None = None
    outcomes: list[str]


class CatalogCourse(CatalogResponse):
    id: str
    programId: str | None
    name: str
    slug: str


class CatalogTopic(CatalogResponse):
    id: str
    courseId: str | None
    parentTopicId: str | None
    title: str
    slug: str
    description: str
    orderIndex: int
    difficulty: str
    status: str
    learningMetadata: LearningMetadata | None = None


_COURSE = "id programId name slug"
_TOPIC = (
    "id courseId parentTopicId title slug description orderIndex difficulty status"
    " learningMetadata { estimatedMinutes outcomes }"
)


class CatalogGateway:
    def __init__(self, gql: GraphQLClient) -> None:
        self._gql = gql

    def create_program(self, actor: AuthContext, name: str) -> str:
        return self._call(
            actor,
            "CreateProgram",
            "mutation",
            "createProgram",
            "id",
            "CreateProgramInput!",
            {"name": name, "status": "active"},
        )["id"]

    def create_course(self, actor: AuthContext, program_id: str, *, name: str, slug: str) -> CatalogCourse:
        result = self._call(
            actor,
            "CreateCourse",
            "mutation",
            "createCourse",
            _COURSE,
            "CreateCourseInput!",
            {"programId": program_id, "name": name, "slug": slug, "status": "active"},
        )
        return CatalogCourse.model_validate(result)

    def create_topic(self, actor: AuthContext, course_id: str, *, title: str, slug: str, order: int) -> CatalogTopic:
        result = self._call(
            actor,
            "CreateTopic",
            "mutation",
            "createTopic",
            _TOPIC,
            "CreateTopicInput!",
            {
                "courseId": course_id,
                "title": title,
                "slug": slug,
                "orderIndex": order,
                "description": "Local course pilot",
                "difficulty": "basic",
                "status": "active",
            },
        )
        return CatalogTopic.model_validate(result)

    def add_prerequisite(self, actor: AuthContext, *, topic_id: str, prerequisite_id: str) -> str:
        result = self._call(
            actor,
            "AddTopicPrerequisite",
            "mutation",
            "addTopicPrerequisite",
            "prerequisiteTopicId",
            "TopicPrerequisiteInput!",
            {"topicId": topic_id, "prerequisiteTopicId": prerequisite_id},
        )
        return result["prerequisiteTopicId"]

    def course(self, actor: AuthContext, course_id: str) -> CatalogCourse:
        query = f"query PilotCourse($id: ID!) {{ course(id: $id) {{ {_COURSE} }} }}"
        data = self._gql.execute("PilotCourse", query, {"id": course_id}, token=actor.token, capture_body=False)
        return CatalogCourse.model_validate(data["course"])

    def topics(self, actor: AuthContext, course_id: str) -> list[CatalogTopic]:
        query = (
            "query PilotTopics($courseId: ID!) { topics(courseId: $courseId, pagination: {limit: 100, offset: 0})"
            f" {{ {_TOPIC} }} }}"
        )
        data = self._gql.execute("PilotTopics", query, {"courseId": course_id}, token=actor.token, capture_body=False)
        if len(data["topics"]) >= 100:
            raise ValueError("Pilot course exceeds the bounded topic listing")
        return [CatalogTopic.model_validate(topic) for topic in data["topics"]]

    def set_learning_metadata(
        self,
        actor: AuthContext,
        topic: CatalogTopic,
        metadata: LearningMetadata,
    ) -> CatalogTopic:
        values = topic.model_dump(exclude={"id", "status", "learningMetadata"})
        values["learningMetadata"] = metadata.model_dump()
        query = f"mutation PilotMetadata($id: ID!, $input: UpdateTopicInput!) {{ updateTopic(id: $id, input: $input) {{ {_TOPIC} }} }}"
        data = self._gql.execute(
            "PilotMetadata", query, {"id": topic.id, "input": values}, token=actor.token, capture_body=False
        )
        return CatalogTopic.model_validate(data["updateTopic"])

    def _call(
        self,
        actor: AuthContext,
        operation: str,
        kind: str,
        field: str,
        selection: str,
        input_type: str,
        values: dict[str, Any],
    ) -> dict[str, Any]:
        query = f"{kind} {operation}($input: {input_type}) {{ {field}(input: $input) {{ {selection} }} }}"
        return self._gql.execute(operation, query, {"input": values}, token=actor.token, capture_body=False)[field]
