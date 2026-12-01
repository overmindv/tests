from __future__ import annotations

import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.api.catalog import LearningMetadata

if TYPE_CHECKING:
    from src.api.catalog import CatalogGateway
    from src.api.gateway import AuthContext


class PilotModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class PilotMetadata(PilotModel):
    estimated_minutes: int = Field(ge=1, le=1200)
    outcomes: list[str] = Field(min_length=1, max_length=8)

    @field_validator("outcomes")
    @classmethod
    def validate_outcomes(cls, outcomes: list[str]) -> list[str]:
        seen = set()
        for outcome in outcomes:
            if (
                not outcome
                or outcome != outcome.strip()
                or len(outcome.encode("utf-8")) > 256
                or any(unicodedata.category(char) == "Cc" for char in outcome)
                or outcome.lower() in seen
            ):
                raise ValueError("Invalid or repeated learning outcome")
            seen.add(outcome.lower())
        return outcomes

    def catalog_value(self) -> LearningMetadata:
        return LearningMetadata(estimatedMinutes=self.estimated_minutes, outcomes=self.outcomes)


class PilotTopic(PilotModel):
    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")
    learning_metadata: PilotMetadata


class CoursePilot(PilotModel):
    course_slug: Literal["algorithms"]
    status: Literal["approved_for_local_pilot"]
    approved_by: Literal["leonidlivshits05"]
    topics: list[PilotTopic] = Field(min_length=5, max_length=5)

    @model_validator(mode="after")
    def validate_course(self) -> CoursePilot:
        if {topic.slug for topic in self.topics} != {"complexity", "sorting", "data-structures", "derevya", "grafy"}:
            raise ValueError("Unexpected pilot topic set")
        if sum(topic.learning_metadata.estimated_minutes for topic in self.topics) != 720:
            raise ValueError("Pilot course must contain twelve hours")
        return self


def load_pilot(path: Path) -> CoursePilot:
    with path.open("rb") as source:
        payload = source.read(64 * 1024 + 1)
    if len(payload) > 64 * 1024:
        raise ValueError("Pilot fixture exceeds 64 KiB")
    return CoursePilot.model_validate_json(payload)


def apply_pilot(
    catalog: CatalogGateway,
    actor: AuthContext,
    pilot: CoursePilot,
    *,
    course_id: str,
    program_id: str,
) -> int:
    course = catalog.course(actor, course_id)
    if not program_id or course.id != course_id or course.programId != program_id or course.slug != pilot.course_slug:
        raise ValueError("Pilot course does not match the selected program and slug")
    topics = catalog.topics(actor, course_id)
    selected = {}
    for topic in topics:
        if topic.courseId != course_id or topic.slug in selected:
            raise ValueError("Ambiguous pilot topic scope")
        selected[topic.slug] = topic
    if any(item.slug not in selected or selected[item.slug].status != "active" for item in pilot.topics):
        raise ValueError("Pilot topics must exist and be active before import")
    changed = 0
    for item in pilot.topics:
        topic = selected[item.slug]
        metadata = item.learning_metadata.catalog_value()
        if topic.learningMetadata != metadata:
            saved = catalog.set_learning_metadata(actor, topic, metadata)
            if saved.learningMetadata != metadata:
                raise ValueError("Catalog did not preserve the pilot metadata")
            changed += 1
    return changed
