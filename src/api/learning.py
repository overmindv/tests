from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from src import generate
from src.api.catalog import LearningMetadata

if TYPE_CHECKING:
    from src.api.gateway import AuthContext
    from src.api.graphql_client import GraphQLClient

MaterialProgress = Literal["TODO", "IN_PROGRESS", "DONE"]
_Result = TypeVar("_Result")


class _LearningResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class Topic(_LearningResponse):
    id: str
    title: str


class GoalTopic(Topic):
    status: str


class PracticeGoal(_LearningResponse):
    topics: list[GoalTopic]
    minutes: int
    sessionCount: int
    revision: int


class PracticeItem(_LearningResponse):
    taskId: str
    taskVersionId: str
    topicId: str
    title: str
    difficulty: str
    taskType: str
    estimatedMinutes: int
    reasonCode: str


class PracticePlan(_LearningResponse):
    policyVersion: str
    totalMinutes: int
    warnings: list[str]
    items: list[PracticeItem]


class PracticeSession(_LearningResponse):
    number: int
    totalMinutes: int
    items: list[PracticeItem]


class TopicInsight(_LearningResponse):
    topicId: str
    title: str
    isTarget: bool
    acceptedTasks: int
    failedTasks: int
    eligibleTasks: int
    plannedTasks: int
    remainingToReadiness: int
    recommendedDifficulty: str
    minimumMinutes: int
    blockedBy: list[Topic]
    nextAction: str
    learningMetadata: LearningMetadata | None = None


class PracticeSchedule(PracticePlan):
    aiStatus: str
    requestedSessions: int
    totalPlannedMinutes: int
    sessions: list[PracticeSession]
    topicInsights: list[TopicInsight]


class LearningMaterial(_LearningResponse):
    id: str
    title: str
    url: str
    action: str
    minutes: int


class LearningPreview(_LearningResponse):
    aiStatus: str
    topics: list[Topic]
    materials: list[LearningMaterial]
    practice: PracticeSchedule | None
    warnings: list[str]


class SavedMaterial(LearningMaterial):
    status: MaterialProgress


class SavedTask(_LearningResponse):
    id: str
    versionId: str
    title: str
    minutes: int
    completed: bool
    completionVersionId: str | None


class SavedPlanSummary(_LearningResponse):
    id: str
    goal: str
    isOwner: bool
    public: bool
    revision: int
    minutes: int
    sessionCount: int
    progressAvailable: bool


class SavedPlan(SavedPlanSummary):
    materials: list[SavedMaterial]
    tasks: list[SavedTask]


_PRACTICE_ITEM = "taskId taskVersionId topicId title difficulty taskType estimatedMinutes reasonCode"
_PRACTICE = f"policyVersion totalMinutes warnings items {{ {_PRACTICE_ITEM} }}"
_SCHEDULE_BASE = (
    f"{_PRACTICE} aiStatus requestedSessions totalPlannedMinutes"
    f" sessions {{ number totalMinutes items {{ {_PRACTICE_ITEM} }} }}"
)
_INSIGHT = (
    "topicId title isTarget acceptedTasks failedTasks eligibleTasks plannedTasks"
    " remainingToReadiness recommendedDifficulty minimumMinutes blockedBy { id title } nextAction"
)
_SCHEDULE = f"{_SCHEDULE_BASE} topicInsights {{ {_INSIGHT} }}"
_SCHEDULE_METADATA = f"{_SCHEDULE_BASE} topicInsights {{ {_INSIGHT} learningMetadata {{ estimatedMinutes outcomes }} }}"
_GOAL = "topics { id title status } minutes sessionCount revision"
_MATERIAL = "id title url action minutes"
_PREVIEW = f"aiStatus topics {{ id title }} materials {{ {_MATERIAL} }} practice {{ {_SCHEDULE} }} warnings"
_SAVED_SUMMARY = "id goal isOwner public revision minutes sessionCount progressAvailable"
_SAVED = (
    f"{_SAVED_SUMMARY} materials {{ {_MATERIAL} status }}"
    " tasks { id versionId title minutes completed completionVersionId }"
)
_PRACTICE_ARGS = {"topicIds": "[ID!]!", "minutes": "Int!"}
_SCHEDULE_ARGS = {**_PRACTICE_ARGS, "sessionCount": "Int", "goal": "String"}
_LEARNING_ARGS = {"goal": "String!", "minutes": "Int!", "sessionCount": "Int!"}
_REVISION_ARGS = {"id": "ID!", "revision": "Int!"}
_SAVED_LIST = TypeAdapter(list[SavedPlanSummary], config=ConfigDict(hide_input_in_errors=True))
_OPTIONAL_GOAL = TypeAdapter(PracticeGoal | None, config=ConfigDict(hide_input_in_errors=True))
_BOOL = TypeAdapter(bool, config=ConfigDict(hide_input_in_errors=True, strict=True))


class LearnerAvailability(_LearningResponse):
    weeklyMinutes: int
    timezone: str
    version: int


class LearnerProfile(_LearningResponse):
    availability: LearnerAvailability | None


class LearnerGoal(_LearningResponse):
    id: str
    title: str
    targetTopics: list[str]
    active: bool
    weeklyMinutes: int
    timezone: str
    version: int


class DiagnosticTask(_LearningResponse):
    taskId: str
    taskVersionId: str
    topicId: str


class DiagnosticCoverage(_LearningResponse):
    topicId: str
    assigned: int
    assessed: int
    observation: str
    uncertainty: str


class DiagnosticReport(_LearningResponse):
    assigned: int
    assessed: int
    topics: list[DiagnosticCoverage]


class LearnerDiagnostic(_LearningResponse):
    id: str
    goalId: str
    goalVersion: int
    status: str
    tasks: list[DiagnosticTask]
    report: DiagnosticReport | None


class StudyPlanItem(_LearningResponse):
    ordinal: int
    stage: str
    kind: str
    resourceId: str
    revisionId: str
    topicId: str
    estimatedMinutes: int
    activityCompletedAt: str | None
    assessment: StudyPlanAssessment | None


class StudyPlanAssessment(_LearningResponse):
    verdict: str
    gradedAt: str


class StudyPlanWeek(_LearningResponse):
    from_: str = Field(alias="from")
    through: str
    capacityMinutes: int
    plannedMinutes: int
    items: list[StudyPlanItem]


class AdaptiveStudyPlan(_LearningResponse):
    goalId: str
    version: int
    stale: bool
    weeklyMinutes: int
    timezone: str
    nextStep: int | None
    blockedReason: str | None
    goalDemonstrated: bool
    weeks: list[StudyPlanWeek]


class PlanFeedback(_LearningResponse):
    requestId: str
    planVersion: int
    action: str


_LEARNER_AVAILABILITY = "availability { weeklyMinutes timezone version }"
_LEARNER_GOAL = "id title targetTopics active weeklyMinutes timezone version"
_LEARNER_DIAGNOSTIC = (
    "id goalId goalVersion status tasks { taskId taskVersionId topicId }"
    " report { assigned assessed topics { topicId assigned assessed observation uncertainty } }"
)
_ADAPTIVE_PLAN = (
    "goalId version stale weeklyMinutes timezone nextStep blockedReason goalDemonstrated"
    " weeks { from through capacityMinutes plannedMinutes items { ordinal stage kind resourceId revisionId topicId"
    " estimatedMinutes activityCompletedAt assessment { verdict gradedAt } } }"
)
_FeedbackAction = Literal["TOO_EASY", "TOO_HARD", "NOT_RELEVANT", "SKIP", "PAUSE", "RESUME", "SET_BUDGET"]


class LearningGateway:
    def __init__(self, gql: GraphQLClient) -> None:
        self._gql = gql

    def practice(self, actor: AuthContext, topic_ids: list[str], minutes: int = 60) -> PracticePlan:
        # The shared E2E job pins a Gateway without session and insight fields.
        return self._call(
            actor,
            "query",
            "practicePlan",
            _PRACTICE,
            PracticePlan.model_validate,
            _PRACTICE_ARGS,
            topicIds=topic_ids,
            minutes=minutes,
        )

    def practice_schedule(
        self,
        actor: AuthContext,
        topic_ids: list[str],
        minutes: int = 60,
        *,
        session_count: int | None = None,
        goal: str | None = None,
        with_metadata: bool = False,
    ) -> PracticeSchedule:
        return self._call(
            actor,
            "query",
            "practicePlan",
            _SCHEDULE_METADATA if with_metadata else _SCHEDULE,
            PracticeSchedule.model_validate,
            _SCHEDULE_ARGS,
            topicIds=topic_ids,
            minutes=minutes,
            sessionCount=session_count,
            goal=goal,
        )

    def preview(self, actor: AuthContext, *, goal: str, minutes: int, session_count: int) -> LearningPreview:
        return self._call(
            actor,
            "query",
            "learningPlan",
            _PREVIEW,
            LearningPreview.model_validate,
            _LEARNING_ARGS,
            goal=goal,
            minutes=minutes,
            sessionCount=session_count,
        )

    def practice_goal(self, actor: AuthContext) -> PracticeGoal | None:
        return self._call(actor, "query", "myPracticeGoal", _GOAL, _OPTIONAL_GOAL.validate_python)

    def save_practice_goal(
        self,
        actor: AuthContext,
        topic_ids: list[str],
        minutes: int,
        *,
        session_count: int | None = None,
    ) -> PracticeGoal:
        return self._call(
            actor,
            "mutation",
            "savePracticeGoal",
            _GOAL,
            PracticeGoal.model_validate,
            {**_PRACTICE_ARGS, "sessionCount": "Int"},
            topicIds=topic_ids,
            minutes=minutes,
            sessionCount=session_count,
        )

    def delete_practice_goal(self, actor: AuthContext) -> bool:
        return self._call(actor, "mutation", "deletePracticeGoal", "", _BOOL.validate_python)

    def list_saved(self, actor: AuthContext) -> list[SavedPlanSummary]:
        return self._call(actor, "query", "myLearningPlans", _SAVED_SUMMARY, _SAVED_LIST.validate_python)

    def saved(self, actor: AuthContext, plan_id: str) -> SavedPlan:
        return self._call(
            actor,
            "query",
            "savedLearningPlan",
            _SAVED,
            SavedPlan.model_validate,
            {"id": "ID!"},
            id=plan_id,
        )

    def save(
        self,
        actor: AuthContext,
        *,
        goal: str,
        minutes: int,
        session_count: int,
        request_id: str | None = None,
    ) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "saveLearningPlan",
            _SAVED,
            SavedPlan.model_validate,
            {**_LEARNING_ARGS, "requestId": "ID!"},
            goal=goal,
            minutes=minutes,
            sessionCount=session_count,
            requestId=request_id or generate.uuid4(),
        )

    def clone(self, actor: AuthContext, plan_id: str, *, request_id: str | None = None) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "cloneLearningPlan",
            _SAVED,
            SavedPlan.model_validate,
            {"id": "ID!", "requestId": "ID!"},
            id=plan_id,
            requestId=request_id or generate.uuid4(),
        )

    def set_public(self, actor: AuthContext, plan_id: str, revision: int, *, public: bool) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "setLearningPlanPublic",
            _SAVED,
            SavedPlan.model_validate,
            {**_REVISION_ARGS, "public": "Boolean!"},
            id=plan_id,
            revision=revision,
            public=public,
        )

    def mark_material(
        self,
        actor: AuthContext,
        plan_id: str,
        revision: int,
        *,
        material_id: str,
        status: MaterialProgress,
    ) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "updateLearningMaterial",
            _SAVED,
            SavedPlan.model_validate,
            {**_REVISION_ARGS, "materialId": "ID!", "status": "MaterialProgress!"},
            id=plan_id,
            revision=revision,
            materialId=material_id,
            status=status,
        )

    def remove_task(self, actor: AuthContext, plan_id: str, revision: int, *, task_id: str) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "removeLearningPlanTask",
            _SAVED,
            SavedPlan.model_validate,
            {**_REVISION_ARGS, "taskId": "ID!"},
            id=plan_id,
            revision=revision,
            taskId=task_id,
        )

    def refresh(self, actor: AuthContext, plan_id: str, revision: int) -> SavedPlan:
        return self._call(
            actor,
            "mutation",
            "refreshLearningPlan",
            _SAVED,
            SavedPlan.model_validate,
            _REVISION_ARGS,
            id=plan_id,
            revision=revision,
        )

    def learner_profile(self, actor: AuthContext) -> LearnerProfile:
        return self._call(actor, "query", "learnerProfile", _LEARNER_AVAILABILITY, LearnerProfile.model_validate)

    def save_availability(
        self,
        actor: AuthContext,
        *,
        weekly_minutes: int,
        timezone: str,
        expected_version: int,
        request_id: str | None = None,
    ) -> LearnerProfile:
        return self._call(
            actor,
            "mutation",
            "saveLearnerProfile",
            _LEARNER_AVAILABILITY,
            LearnerProfile.model_validate,
            {"input": "LearnerAvailabilityInput!", "expectedVersion": "Int!", "requestId": "ID!"},
            input={"weeklyMinutes": weekly_minutes, "timezone": timezone},
            expectedVersion=expected_version,
            requestId=request_id or str(uuid4()),
        )

    def learner_goal(self, actor: AuthContext, goal_id: str) -> LearnerGoal:
        return self._call(
            actor,
            "query",
            "learnerGoal",
            _LEARNER_GOAL,
            LearnerGoal.model_validate,
            {"id": "ID!"},
            id=goal_id,
        )

    def create_learner_goal(
        self,
        actor: AuthContext,
        *,
        title: str,
        topic_ids: list[str],
        weekly_minutes: int,
        deadline: str | None = None,
        languages: list[str] | None = None,
        request_id: str | None = None,
    ) -> LearnerGoal:
        return self._call(
            actor,
            "mutation",
            "createLearnerGoal",
            _LEARNER_GOAL,
            LearnerGoal.model_validate,
            {"input": "LearnerGoalInput!", "requestId": "ID!"},
            input={
                "title": title,
                "targetTopics": topic_ids,
                "deadline": deadline,
                "weeklyMinutes": weekly_minutes,
                "active": True,
                "languages": languages or [],
                "formats": [],
                "selfAssessments": [],
            },
            requestId=request_id or str(uuid4()),
        )

    def delete_learner_goal(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        expected_version: int,
        request_id: str | None = None,
    ) -> bool:
        return self._call(
            actor,
            "mutation",
            "deleteLearnerGoal",
            "",
            TypeAdapter(bool).validate_python,
            {"id": "ID!", "expectedVersion": "Int!", "requestId": "ID!"},
            id=goal_id,
            expectedVersion=expected_version,
            requestId=request_id or str(uuid4()),
        )

    def diagnostic(self, actor: AuthContext, goal_id: str) -> LearnerDiagnostic:
        return self._call(
            actor,
            "query",
            "learnerDiagnostic",
            _LEARNER_DIAGNOSTIC,
            LearnerDiagnostic.model_validate,
            {"goalId": "ID!"},
            goalId=goal_id,
        )

    def start_diagnostic(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        goal_version: int,
        budget_minutes: int = 0,
    ) -> LearnerDiagnostic:
        return self._call(
            actor,
            "mutation",
            "startLearnerDiagnostic",
            _LEARNER_DIAGNOSTIC,
            LearnerDiagnostic.model_validate,
            {"goalId": "ID!", "goalVersion": "Int!", "budgetMinutes": "Int!"},
            goalId=goal_id,
            goalVersion=goal_version,
            budgetMinutes=budget_minutes,
        )

    def skip_diagnostic(self, actor: AuthContext, goal_id: str, *, goal_version: int) -> LearnerDiagnostic:
        return self._call(
            actor,
            "mutation",
            "skipLearnerDiagnostic",
            _LEARNER_DIAGNOSTIC,
            LearnerDiagnostic.model_validate,
            {"goalId": "ID!", "goalVersion": "Int!"},
            goalId=goal_id,
            goalVersion=goal_version,
        )

    def finish_diagnostic(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        goal_version: int,
        session_id: str,
        allow_partial: bool = False,
    ) -> LearnerDiagnostic:
        return self._call(
            actor,
            "mutation",
            "finalizeLearnerDiagnostic",
            _LEARNER_DIAGNOSTIC,
            LearnerDiagnostic.model_validate,
            {"goalId": "ID!", "goalVersion": "Int!", "sessionId": "ID!", "allowPartial": "Boolean!"},
            goalId=goal_id,
            goalVersion=goal_version,
            sessionId=session_id,
            allowPartial=allow_partial,
        )

    def study_plan(self, actor: AuthContext, goal_id: str) -> AdaptiveStudyPlan:
        return self._call(
            actor,
            "query",
            "currentLearningPlan",
            _ADAPTIVE_PLAN,
            AdaptiveStudyPlan.model_validate,
            {"goalId": "ID!"},
            goalId=goal_id,
        )

    def generate_study_plan(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        goal_version: int,
        availability_version: int,
        plan_version: int,
        request_id: str | None = None,
    ) -> AdaptiveStudyPlan:
        return self._call(
            actor,
            "mutation",
            "generateLearningPlan",
            _ADAPTIVE_PLAN,
            AdaptiveStudyPlan.model_validate,
            {
                "goalId": "ID!",
                "goalVersion": "Int!",
                "availabilityVersion": "Int!",
                "planVersion": "Int!",
                "requestId": "ID!",
            },
            goalId=goal_id,
            goalVersion=goal_version,
            availabilityVersion=availability_version,
            planVersion=plan_version,
            requestId=request_id or str(uuid4()),
        )

    def plan_feedback(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        plan_version: int,
        action: _FeedbackAction,
        ordinal: int | None = None,
        weekly_minutes: int | None = None,
        request_id: str | None = None,
    ) -> PlanFeedback:
        return self._call(
            actor,
            "mutation",
            "submitLearningPlanFeedback",
            "requestId planVersion action",
            PlanFeedback.model_validate,
            {"goalId": "ID!", "input": "LearnerStudyPlanFeedbackInput!", "requestId": "ID!"},
            goalId=goal_id,
            input={"planVersion": plan_version, "action": action, "ordinal": ordinal, "weeklyMinutes": weekly_minutes},
            requestId=request_id or str(uuid4()),
        )

    def advance_study_step(
        self,
        actor: AuthContext,
        goal_id: str,
        *,
        plan_version: int,
        ordinal: int,
        assess: bool = False,
    ) -> AdaptiveStudyPlan:
        field = "recordLearningPlanStepAssessment" if assess else "completeLearningPlanStepActivity"
        return self._call(
            actor,
            "mutation",
            field,
            _ADAPTIVE_PLAN,
            AdaptiveStudyPlan.model_validate,
            {"goalId": "ID!", "planVersion": "Int!", "ordinal": "Int!"},
            goalId=goal_id,
            planVersion=plan_version,
            ordinal=ordinal,
        )

    def _call(
        self,
        actor: AuthContext,
        kind: str,
        field: str,
        selection: str,
        decode: Callable[[Any], _Result],
        arg_types: dict[str, str] | None = None,
        **variables: Any,
    ) -> _Result:
        operation = field[0].upper() + field[1:]
        declaration = (
            "(" + ", ".join(f"${name}: {type_}" for name, type_ in arg_types.items()) + ")" if arg_types else ""
        )
        arguments = "(" + ", ".join(f"{name}: ${name}" for name in arg_types) + ")" if arg_types else ""
        fields = f" {{ {selection} }}" if selection else ""
        query = f"{kind} {operation}{declaration} {{ {field}{arguments}{fields} }}"
        return decode(self._gql.execute(operation, query, variables, token=actor.token, capture_body=False)[field])
