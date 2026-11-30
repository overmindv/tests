from threading import Event

import pytest

from scripts import restart_recovery

PROJECT = "ovm-graded-0123456789abcdef"
CONTAINER = "a" * 64


@pytest.mark.parametrize(("target", "service"), [("broker", "kafka"), ("db", "tasks-db")])
def test_restart_uses_only_the_target_of_this_project(tmp_path, monkeypatch, target, service):
    actions = []

    def docker(*args, timeout=15):
        actions.append(args[0])
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={PROJECT}" in args
            assert f"label=com.docker.compose.service={service}" in args
            return CONTAINER
        assert args[-1] == CONTAINER
        if args[0] == "inspect":
            return "healthy" if "start" in actions else "false"
        return ""

    monkeypatch.setattr(restart_recovery, "_docker", docker)
    (tmp_path / f"{target}-stop.request").touch()
    (tmp_path / f"{target}-probe.confirmed").touch()
    restart_recovery._recover(PROJECT, tmp_path, Event(), target)
    assert actions == ["ps", "stop", "inspect", "start", "inspect"]
    assert (tmp_path / f"{target}-ready").is_file()
    assert (tmp_path / f"{target}-recovery-control.json").is_file()


def test_timeout_while_db_is_stopped_still_starts_it(tmp_path, monkeypatch):
    actions = []

    def docker(*args, timeout=15):
        actions.append(args[0])
        return CONTAINER if args[0] == "ps" else "false"

    monkeypatch.setattr(restart_recovery, "_docker", docker)
    monkeypatch.setattr(restart_recovery, "_wait_marker", lambda path, *_: path.name == "db-stop.request")
    with pytest.raises(RuntimeError, match="without confirming"):
        restart_recovery._recover(PROJECT, tmp_path, Event(), "db")
    assert actions == ["ps", "stop", "inspect", "start"]
    assert not (tmp_path / "db-ready").exists()


def test_recovery_refuses_a_shared_project(tmp_path):
    with (
        pytest.raises(ValueError, match="isolated graded project"),
        restart_recovery.restart_recovery("overmindv", tmp_path, "db"),
    ):
        pytest.fail("unexpected recovery on a shared project")


def test_recovery_refuses_an_unknown_target(tmp_path):
    with (
        pytest.raises(ValueError, match="Unsupported graded recovery target"),
        restart_recovery.restart_recovery(PROJECT, tmp_path, "users-db"),
    ):
        pytest.fail("unexpected recovery for a service outside the allowlist")
