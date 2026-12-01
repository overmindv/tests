from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.http_error import HttpError

spec = importlib.util.spec_from_file_location(
    "kafka_activity_scenario", Path(__file__).resolve().parents[1] / "tests/test_kafka_activity.py"
)
scenario = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scenario)


def test_content_readiness_uses_only_a_bounded_catalog_read():
    api = Mock()
    actor = SimpleNamespace(user_id="fixture-user")
    assert scenario._content_ready(api, actor) is True
    api.materials.catalog.assert_called_once_with(actor, author_id=actor.user_id, limit=1)
    api.materials.create_draft.assert_not_called()


@pytest.mark.parametrize("code", ["PERMISSION_DENIED", "UNAUTHENTICATED", "INTERNAL_ERROR", "SERVICE_UNAVAILABLE"])
def test_content_readiness_retries_only_service_unavailable(code):
    api = Mock()
    error = HttpError("Rejected", response={"errors": [{"extensions": {"code": code}}]})
    api.materials.catalog.side_effect = error
    actor = SimpleNamespace(user_id="fixture-user")
    if code == "SERVICE_UNAVAILABLE":
        assert scenario._content_ready(api, actor) is False
    else:
        with pytest.raises(HttpError):
            scenario._content_ready(api, actor)
    api.materials.create_draft.assert_not_called()
