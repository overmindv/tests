"""Фикстуры сценариев: api, admin, regular_user.

Здесь живёт «инфраструктура сценария» — подготовка сущностей и их
очистка. Тест-разработчик просто объявляет нужные фикстуры параметрами
теста и пишет шаги.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack

import pytest

from src.api.gateway import AuthContext, Gateway
from src.scenario_data import ScenarioData


@pytest.fixture(scope="function")
def api() -> Iterator[Gateway]:
    """Готовый фасад api-gateway (без аутентификации)."""
    gateway = Gateway()
    try:
        yield gateway
    finally:
        gateway.gql.session.close()


@pytest.fixture(scope="function")
def admin(api: Gateway) -> AuthContext:
    return api.login_bootstrap_superuser()


@pytest.fixture(scope="function")
def scenario_data(api: Gateway) -> Iterator[ScenarioData]:
    with ExitStack() as cleanup:
        yield ScenarioData(api, cleanup)


@pytest.fixture(scope="function")
def regular_user(scenario_data: ScenarioData) -> AuthContext:
    return scenario_data.user()


@pytest.fixture(scope="function")
def learner_pair(scenario_data: ScenarioData) -> tuple[AuthContext, AuthContext]:
    """Два независимых аккаунта для проверки доступа к целям и истории начислений."""
    return scenario_data.user(), scenario_data.user()


@pytest.fixture(scope="function")
def material_review_actors(
    scenario_data: ScenarioData,
    admin: AuthContext,
) -> tuple[str, AuthContext, AuthContext]:
    """Отдельная тема, автор и рецензент с правом только на эту тему."""
    topic_id = scenario_data.topic(admin, "Тема проверки материала")
    return topic_id, scenario_data.user(), scenario_data.reviewer(admin, topic_id)
