from threading import Event

import pytest

from scripts import broker_recovery

PROJECT = "ovm-graded-0123456789abcdef"
BROKER = "a" * 64


def test_restart_uses_only_the_broker_of_this_project(tmp_path, monkeypatch):
    actions = []

    def docker(*args, timeout=15):
        actions.append(args[0])
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={PROJECT}" in args
            assert "label=com.docker.compose.service=kafka" in args
            return BROKER
        assert args[-1] == BROKER
        if args[0] == "inspect":
            return "healthy" if "start" in actions else "false"
        return ""

    monkeypatch.setattr(broker_recovery, "_docker", docker)
    (tmp_path / "broker-stop.request").touch()
    (tmp_path / "broker-queue.confirmed").touch()
    broker_recovery._recover(PROJECT, tmp_path, Event())
    assert actions == ["ps", "stop", "inspect", "start", "inspect"]
    assert (tmp_path / "broker-ready").is_file()
    assert (tmp_path / "broker-recovery-control.json").is_file()


def test_timeout_while_broker_is_stopped_still_starts_it(tmp_path, monkeypatch):
    actions = []

    def docker(*args, timeout=15):
        actions.append(args[0])
        return BROKER if args[0] == "ps" else "false"

    monkeypatch.setattr(broker_recovery, "_docker", docker)
    monkeypatch.setattr(broker_recovery, "_wait_marker", lambda path, *_: path.name == "broker-stop.request")
    with pytest.raises(RuntimeError, match="without confirming"):
        broker_recovery._recover(PROJECT, tmp_path, Event())
    assert actions == ["ps", "stop", "inspect", "start"]
    assert not (tmp_path / "broker-ready").exists()


def test_recovery_refuses_a_shared_project(tmp_path):
    with (
        pytest.raises(ValueError, match="isolated graded project"),
        broker_recovery.broker_recovery("overmindv", tmp_path),
    ):
        pytest.fail("unexpected recovery on a shared project")
