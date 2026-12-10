"""Типизированный фасад api-gateway: методы сценариев поверх GraphQL-клиента.

Именно этот модуль использует тест-разработчик в сценариях. Методы
принимают/возвращают pydantic-модели и AuthContext (не сырые dict),
чтобы тест оставался читаемым: `task.id`, `submission.verdict`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src import generate, report
from src.api.catalog import CatalogGateway
from src.api.cookie_session import CookieSession
from src.api.feed import FeedGateway
from src.api.graphql_client import GraphQLClient
from src.api.learning import LearningGateway, PracticePlan
from src.api.materials import MaterialGateway
from src.api.media import MediaGateway
from src.api.rating import RatingGateway
from src.configuration import config

# ------------------------------- Модели ответов -------------------------------
_USER_FIELDS = "id email username roles isAdmin isSuperuser"
_CODE_FIELDS = (
    "id status taskId taskVersionId taskVersionNumber language sourceFileName"
    " verdict tests { testId verdict stdout stderr durationMs memoryBytes }"
    " createdAt updatedAt completedAt"
)
_CODE_DIAGNOSTICS = (
    " runMode executionId"
    " compilation { exitCode stdout stderr durationMs memoryBytes }"
    " execution { exitCode stdout stderr durationMs memoryBytes }"
    " failure { code message }"
)
CodeRunMode = Literal["samples", "graded"]
ProgrammingLanguage = Literal["python", "go", "sqlite"]


class TaskOption(BaseModel):
    id: str
    text: str
    position: int
    isCorrect: bool


class Task(BaseModel):
    id: str
    status: str
    taskVersionId: str
    versionNumber: int
    title: str
    taskType: str
    difficulty: str
    options: list[TaskOption] = Field(default_factory=list)


class Submission(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str
    correct: bool
    verdict: str
    correctOptionIds: list[str] = Field(default_factory=list)
    taskUpdated: bool | None = None
    latestTaskVersionId: str | None = None
    latestVersionNumber: int | None = None


class ITExecutionTestResult(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    testId: str
    verdict: str
    stdout: str = ""
    stderr: str = ""
    durationMs: int = 0
    memoryBytes: int = 0


class ITExecutionPhase(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    exitCode: int | None
    stdout: str
    stderr: str
    durationMs: int
    memoryBytes: int


class ITExecutionFailure(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    code: str
    message: str


class ITCodeSubmission(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    id: str
    status: str
    runMode: CodeRunMode | None = None
    executionId: str | None = None
    taskId: str | None = None
    taskVersionId: str | None = None
    taskVersionNumber: int | None = None
    language: ProgrammingLanguage | None = None
    sourceFileName: str | None = None
    verdict: str | None = None
    compilation: ITExecutionPhase | None = None
    execution: ITExecutionPhase | None = None
    failure: ITExecutionFailure | None = None
    tests: list[ITExecutionTestResult] = Field(default_factory=list)
    createdAt: str | None = None
    updatedAt: str | None = None
    completedAt: str | None = None


class ITCodeSubmissionPage(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    items: list[ITCodeSubmission]
    limit: int
    offset: int


@dataclass
class AuthContext:
    """Контекст аутентифицированного пользователя (для подготовки данных)."""

    token: str = field(repr=False)
    user_id: str
    email: str
    username: str
    is_admin: bool = False
    is_superuser: bool = False
    password: str | None = field(default=None, repr=False)


# ------------------------------- GraphQL-строки -------------------------------
def _code_operation(declaration: str, call: str, *, select_mode: bool) -> str:
    fields = _CODE_FIELDS + _CODE_DIAGNOSTICS if select_mode else _CODE_FIELDS
    return f"{declaration} {{ {call} {{ {fields} }} }}"


_SUBMIT_CODE = "mutation SubmitITTaskCode($taskId: ID!, $input: ITCodeSubmissionInput!)"
_SUBMIT_CALL = "submitITTaskCode(taskId: $taskId, input: $input)"
_GET_CODE = "query ItCodeSubmission($id: ID!)"
_GET_CALL = "itCodeSubmission(id: $id)"


_Q = {
    "create_topic": "mutation CreateTopic($input: CreateTopicInput!) { createTopic(input: $input) { id title status } }",
    "delete_topic": "mutation DeleteTopic($id: ID!) { deleteTopic(id: $id) }",
    "delete_task": "mutation DeleteTask($id: ID!) { deleteITTask(id: $id) }",
    "me": "query Me { me { id } }",
    "logout": "mutation Logout { logout }",
    "register": (
        "mutation Register($input: RegisterInput!) {"
        f" register(input: $input) {{ token expiresAt user {{ {_USER_FIELDS} }} }}"
        "}"
    ),
    "login": (
        "mutation Login($input: LoginInput!) {"
        f" login(input: $input) {{ token expiresAt user {{ {_USER_FIELDS} }} }}"
        "}"
    ),
    "set_admin": (
        "mutation SetUserAdminByUsername($username: String!, $admin: Boolean!) {"
        f" setUserAdminByUsername(username: $username, admin: $admin) {{ {_USER_FIELDS} }}"
        "}"
    ),
    "delete_user": "mutation DeleteUser($id: ID!) { deleteUser(id: $id) }",
    "create_task": (
        "mutation CreateITTask($input: ITTaskInput!) {"
        " createITTask(input: $input) {"
        " id status taskVersionId versionNumber title taskType difficulty"
        " options { id text position isCorrect }"
        " }"
        "}"
    ),
    "change_status": (
        "mutation ChangeITTaskStatus($id: ID!, $status: ITTaskStatus!) {"
        " changeITTaskStatus(id: $id, status: $status) { id status }"
        "}"
    ),
    "submit_answer": (
        "mutation SubmitITTaskAnswer($taskId: ID!, $input: ITSubmissionInput!) {"
        " submitITTaskAnswer(taskId: $taskId, input: $input) {"
        " id correct verdict correctOptionIds taskUpdated latestTaskVersionId latestVersionNumber"
        " }"
        "}"
    ),
    "get_submission": "query ItSubmission($id: ID!) { itSubmission(id: $id) { id correct verdict } }",
    "my_submissions": (
        "query MyITSubmissions($taskId: ID, $pagination: PaginationInput) {"
        " myITSubmissions(taskId: $taskId, pagination: $pagination) {"
        " items { id correct verdict taskVersionNumber taskUpdated createdAt }"
        " limit offset"
        " }"
        "}"
    ),
    "start_collection": (
        "mutation StartTaskCollection($input: StartTaskCollectionInput!) {"
        " startTaskCollection(input: $input) {"
        " id status idempotencyKey requestedBy maxItemsPerSource"
        " sources { id kind sourceId url status }"
        " }"
        "}"
    ),
    "submit_code": _code_operation(_SUBMIT_CODE, _SUBMIT_CALL, select_mode=False),
    "submit_code_mode": _code_operation(_SUBMIT_CODE, _SUBMIT_CALL, select_mode=True),
    "get_code_submission": _code_operation(_GET_CODE, _GET_CALL, select_mode=False),
    "get_code_submission_mode": _code_operation(_GET_CODE, _GET_CALL, select_mode=True),
    "my_code_submissions": (
        "query MyCodeSubmissions($taskId: ID!, $pagination: PaginationInput!) {"
        " myITCodeSubmissions(taskId: $taskId, pagination: $pagination) {"
        f" items {{ {_CODE_FIELDS}{_CODE_DIAGNOSTICS} }} limit offset"
        " } }"
    ),
    "admin_tasks": (
        "query AdminITTasks($filter: ITAdminTaskFilter, $pagination: PaginationInput) {"
        " adminITTasks(filter: $filter, pagination: $pagination) {"
        " items { id status taskType title difficulty taskVersionId versionNumber }"
        " limit offset"
        " }"
        "}"
    ),
    "admin_task": (
        "query AdminITTask($id: ID!) {"
        " adminITTask(id: $id) {"
        " id status taskType title statement difficulty"
        " taskVersionId versionNumber"
        " options { id text position isCorrect }"
        " examples { input output explanation }"
        " }"
        "}"
    ),
}


def _token(ctx_or_token: AuthContext | str | None = None) -> str | None:
    """Извлечь токен из AuthContext либо использовать строку токена."""
    if isinstance(ctx_or_token, AuthContext):
        return ctx_or_token.token
    return ctx_or_token


class Gateway:
    """Единая точка входа в api-gateway для e2e-сценариев."""

    def __init__(self, client: GraphQLClient | None = None) -> None:
        self.gql = client or GraphQLClient()
        self.catalog = CatalogGateway(self.gql)
        self.learning = LearningGateway(self.gql)
        self.materials = MaterialGateway(self.gql)
        self.rating = RatingGateway(self.gql)
        self.feed = FeedGateway(self.gql)
        self.media = MediaGateway(self.gql)

    # ----------------------------------- Auth ---------------------------------
    def register(self, email: str, password: str, username: str) -> AuthContext:
        with report.step("Регистрируем пользователя {email}", email=email):
            data = self.gql.execute(
                "register",
                _Q["register"],
                {"input": {"email": email, "password": password, "username": username}},
            )
        return self._auth_from_payload(data["register"], password=password)

    def login(self, email: str, password: str) -> AuthContext:
        with report.step("Логинимся как {email}", email=email):
            data = self.gql.execute(
                "login",
                _Q["login"],
                {"input": {"email": email, "password": password}},
            )
        return self._auth_from_payload(data["login"], password=password)

    def current_user_id(self, actor: AuthContext) -> str:
        data = self.gql.execute("me", _Q["me"], token=actor.token, capture_body=False)
        return data["me"]["id"]

    def logout(self, actor: AuthContext) -> bool:
        data = self.gql.execute("logout", _Q["logout"], token=actor.token, capture_body=False)
        return data["logout"]

    def cookie_session(self) -> CookieSession:
        return CookieSession(self.gql.base_url)

    def set_admin_by_username(self, admin: AuthContext, username: str, admin_flag: bool = True) -> dict:
        with report.step("Назначаем роль admin пользователю {username}", username=username):
            return self.gql.execute(
                "set_admin",
                _Q["set_admin"],
                {"username": username, "admin": admin_flag},
                token=admin.token,
            )["setUserAdminByUsername"]

    def delete_user(self, ctx: AuthContext, user_id: str) -> bool:
        with report.step("Удаляем пользователя {user_id}", user_id=user_id):
            return self.gql.execute("delete_user", _Q["delete_user"], {"id": user_id}, token=ctx.token)["deleteUser"]

    def create_admin(self, email: str, password: str, username: str) -> AuthContext:
        """Зарегистрировать пользователя и сделать его администратором.

        Требует, чтобы вызывающий (actor) уже был админом/суперпользователем;
        для первого админа используйте `login_bootstrap_superuser()`.
        """
        with report.step("Создаём администратора {username}", username=username):
            candidate = self.register(email, password, username)
            self.set_admin_by_username(candidate, username, admin_flag=True)
            return self.login(email, password)

    def login_bootstrap_superuser(self) -> AuthContext:
        """Войти как bootstrap-суперпользователь (сеется users-сервисом при старте).

        Это единственный пользователь с правами, достаточными для admin-операций
        и для назначения роли admin другим пользователям.
        """
        email = config.BOOTSTRAP_SUPERUSER_EMAIL
        password = config.BOOTSTRAP_SUPERUSER_PASSWORD
        if not email or not password or password == "__GENERATE__":
            raise ValueError("Set BOOTSTRAP_SUPERUSER_EMAIL and BOOTSTRAP_SUPERUSER_PASSWORD")
        return self.login(email, password)

    def create_topic(self, admin: AuthContext, title: str) -> dict:
        return self.gql.execute("create_topic", _Q["create_topic"],
                                {"input": {"title": title, "status": "active"}}, token=admin.token)["createTopic"]

    def delete_topic(self, admin: AuthContext, topic_id: str) -> bool:
        return self.gql.execute("delete_topic", _Q["delete_topic"], {"id": topic_id}, token=admin.token)["deleteTopic"]

    def delete_task(self, admin: AuthContext, task_id: str) -> bool:
        return self.gql.execute("delete_task", _Q["delete_task"], {"id": task_id}, token=admin.token)["deleteITTask"]

    def practice_plan(self, user: AuthContext, topic_ids: list[str], minutes: int = 60) -> PracticePlan:
        return self.learning.practice(user, topic_ids, minutes)

    # ----------------------------------- Tasks --------------------------------
    def create_task(
        self,
        admin: AuthContext,
        title: str,
        statement: str,
        options: list[tuple[str, bool]],
        task_type: str = "single_choice",
        difficulty: str = "easy",
        tags: list[str] | None = None,
        examples: list[dict] | None = None,
        constraints: list[str] | None = None,
        topic_id: str | None = None,
        estimated_minutes: int | None = None,
    ) -> Task:
        task_input: dict[str, Any] = {
            "title": title,
            "statement": statement,
            "taskType": task_type,
            "difficulty": difficulty,
            "options": [{"text": text, "isCorrect": is_correct} for text, is_correct in options],
        }
        if topic_id is not None:
            task_input["topicId"] = topic_id
        if estimated_minutes is not None:
            task_input["estimatedMinutes"] = estimated_minutes
        if tags is not None:
            task_input["tags"] = tags
        if examples is not None:
            task_input["examples"] = examples
        if constraints is not None:
            task_input["constraints"] = constraints
        with report.step("Создаём задачу '{title}'", title=title):
            data = self.gql.execute(
                "create_task",
                _Q["create_task"],
                {"input": task_input},
                token=admin.token,
            )
        return Task.model_validate(data["createITTask"])

    def change_task_status(self, admin: AuthContext, task_id: str, status: str = "published") -> dict:
        """Изменить статус задачи. Возвращает {'id': ..., 'status': ...}."""
        with report.step("Переводим задачу {task_id} в статус {status}", task_id=task_id, status=status):
            result = self.gql.execute(
                "change_status",
                _Q["change_status"],
                {"id": task_id, "status": status},
                token=admin.token,
            )
        return result["changeITTaskStatus"]

    def submit_answer(
        self,
        user: AuthContext,
        task_id: str,
        task_version_id: str,
        selected_option_ids: list[str],
        idempotency_key: str | None = None,
    ) -> Submission:
        with report.step("Отправляем ответ на задачу {task_id}", task_id=task_id):
            data = self.gql.execute(
                "submit_answer",
                _Q["submit_answer"],
                {
                    "taskId": task_id,
                    "input": {
                        "taskVersionId": task_version_id,
                        "idempotencyKey": idempotency_key or generate.uuid4(),
                        "selectedOptionIds": selected_option_ids,
                    },
                },
                token=user.token,
                capture_body=False,
            )
        return Submission.model_validate(data["submitITTaskAnswer"])

    def get_submission(self, user: AuthContext, submission_id: str) -> Submission:
        data = self.gql.execute(
            "get_submission",
            _Q["get_submission"],
            {"id": submission_id},
            token=user.token,
            capture_body=False,
        )
        return Submission.model_validate(data["itSubmission"])

    def my_submissions(self, user: AuthContext, task_id: str | None = None) -> list[dict]:
        with report.step("Получаем историю решений по задаче {task_id}", task_id=task_id or "—"):
            data = self.gql.execute(
                "my_submissions",
                _Q["my_submissions"],
                {"taskId": task_id, "pagination": {"limit": 50, "offset": 0}},
                token=user.token,
                capture_body=False,
            )
        return data.get("myITSubmissions", {}).get("items", [])

    # --------------------------- Collection (сбор задач) ----------------------
    def start_task_collection(
        self,
        admin: AuthContext,
        website_urls: list[str],
        idempotency_key: str | None = None,
    ) -> dict:
        """Запустить асинхронный сбор задач по прямым HTTPS-ссылкам (task-hunter).

        Возвращает созданную джобу (dict): {id, status, idempotencyKey, sources, ...}.
        """
        with report.step("Запускаем сбор задач по ссылкам {n}", n=len(website_urls)):
            data = self.gql.execute(
                "start_collection",
                _Q["start_collection"],
                {
                    "input": {
                        "idempotencyKey": idempotency_key or generate.uuid4(),
                        "websiteUrls": website_urls,
                    }
                },
                token=admin.token,
            )
        return data["startTaskCollection"]

    # --------------------------- Кодовые решения ------------------------------
    def submit_code(
        self,
        user: AuthContext,
        task: Task,
        source: str | bytes,
        filename: str = "solution.py",
        language: ProgrammingLanguage = "python",
        idempotency_key: str | None = None,
        *,
        run_mode: CodeRunMode | None = None,
    ) -> ITCodeSubmission:
        """Отправить файл решения-кода по задаче (уходит по Кафке в sandbox).

        Возвращает немедленно созданную посылку (status="queued", verdict=None).
        """
        source_bytes = source.encode("utf-8") if isinstance(source, str) else source
        variables = _code_variables(task, language, idempotency_key, run_mode, file=None)
        file_map = {"0": ["variables.input.file"]}
        files = {"0": (filename, source_bytes, "text/x-python" if language == "python" else "text/plain")}
        query = _Q["submit_code"] if run_mode is None else _Q["submit_code_mode"]
        with report.step("Отправляем решение-код по задаче {task_id}", task_id=task.id):
            data = self.gql.execute_upload(
                "submit_code",
                query,
                variables,
                file_map,
                files,
                token=user.token,
                capture_body=False,
            )
        return ITCodeSubmission.model_validate(data["submitITTaskCode"])

    def submit_source(
        self,
        user: AuthContext,
        task: Task,
        source: str,
        *,
        language: ProgrammingLanguage = "python",
        run_mode: CodeRunMode = "samples",
        idempotency_key: str | None = None,
    ) -> ITCodeSubmission:
        with report.step("Отправляем текст решения по задаче {task_id}", task_id=task.id):
            data = self.gql.execute(
                "submit_code",
                _Q["submit_code_mode"],
                _code_variables(task, language, idempotency_key, run_mode, sourceCode=source),
                token=user.token,
                capture_body=False,
            )
        return ITCodeSubmission.model_validate(data["submitITTaskCode"])

    def get_code_submission(
        self, user: AuthContext, submission_id: str, *, include_run_mode: bool = False,
    ) -> ITCodeSubmission:
        query = _Q["get_code_submission_mode"] if include_run_mode else _Q["get_code_submission"]
        with report.step("Получаем статус кодовой посылки {submission_id}", submission_id=submission_id):
            data = self.gql.execute(
                "get_code_submission",
                query,
                {"id": submission_id},
                token=user.token,
                capture_body=False,
            )
        return ITCodeSubmission.model_validate(data["itCodeSubmission"])

    def my_code_submissions(
        self, user: AuthContext, task_id: str, *, limit: int = 20, offset: int = 0,
    ) -> ITCodeSubmissionPage:
        data = self.gql.execute(
            "my_code_submissions",
            _Q["my_code_submissions"],
            {"taskId": task_id, "pagination": {"limit": limit, "offset": offset}},
            token=user.token,
            capture_body=False,
        )
        return ITCodeSubmissionPage.model_validate(data["myITCodeSubmissions"])

    def admin_it_task(self, admin: AuthContext, task_id: str) -> Task:
        data = self.gql.execute("admin_task", _Q["admin_task"], {"id": task_id}, token=admin.token)
        return Task.model_validate(data["adminITTask"])

    def admin_it_tasks(self, admin: AuthContext, task_type: str | None = None) -> list[dict]:
        """Полные IT-задачи (включая собранные task-hunter'ом): id, варианты, примеры.

        Список отдаёт только сводки (`ITTaskSummary`), поэтому для каждой задачи
        докантожу полный объект через `adminITTask`, чтобы вернуть примеры.
        """
        task_filter = {"taskType": task_type} if task_type else {}
        with report.step("Получаем список задач (filter={task_type})", task_type=task_type or "—"):
            data = self.gql.execute(
                "admin_tasks",
                _Q["admin_tasks"],
                {"filter": task_filter, "pagination": {"limit": 100, "offset": 0}},
                token=admin.token,
            )
        summaries = data.get("adminITTasks", {}).get("items", [])
        full_tasks = []
        for summary in summaries:
            full = self.gql.execute(
                "admin_task",
                _Q["admin_task"],
                {"id": summary["id"]},
                token=admin.token,
            ).get("adminITTask", {})
            full_tasks.append(full)
        return full_tasks

    @staticmethod
    def _auth_from_payload(payload: dict, password: str | None) -> AuthContext:
        user = payload["user"]
        return AuthContext(
            token=payload["token"],
            user_id=user["id"],
            email=user["email"],
            username=user["username"],
            is_admin=user.get("isAdmin", False),
            is_superuser=user.get("isSuperuser", False),
            password=password,
        )


def _code_variables(
    task: Task,
    language: ProgrammingLanguage,
    idempotency_key: str | None,
    run_mode: CodeRunMode | None,
    **submission: Any,
) -> dict[str, Any]:
    values = {
        "taskVersionId": task.taskVersionId,
        "idempotencyKey": idempotency_key or generate.uuid4(),
        "language": language,
        **submission,
    }
    # The Gateway pinned in the shared E2E job has no runMode field.
    if run_mode is not None:
        values["runMode"] = run_mode
    return {"taskId": task.id, "input": values}
