import json
from subprocess import CalledProcessError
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


def test_offsets_select_only_the_request_partition():
    output = """
GROUP TOPIC PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG CONSUMER-ID HOST CLIENT-ID
sandbox-code-execution-v1 code-execution.retry.v1 0 1 1 0 - - -
sandbox-code-execution-v1 code-execution.requests.v1 0 2 10 8 - - -
"""
    assert restart_recovery._parse_offsets(output) == (2, 10)


def test_uncommitted_offset_is_not_zero_lag():
    output = "sandbox-code-execution-v1 code-execution.requests.v1 0 - 2 - - - -"
    assert restart_recovery._parse_offsets(output) is None


@pytest.mark.parametrize(("partition", "lag"), [("1", "8"), ("0", "7"), ("0", "-1")])
def test_offsets_reject_unexpected_partition_or_lag(partition, lag):
    output = f"sandbox-code-execution-v1 code-execution.requests.v1 {partition} 2 10 {lag} - - -"
    with pytest.raises(RuntimeError):
        restart_recovery._parse_offsets(output)


def test_worker_recovery_samples_actual_offsets_in_order(tmp_path, monkeypatch):
    broker = "b" * 64
    actions = []
    offsets = iter([(2, 2), (2, 10), (10, 10)])

    def docker(*args, timeout=15):
        actions.append(args[0])
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={PROJECT}" in args
            return broker if args[-1] == "label=com.docker.compose.service=kafka" else CONTAINER
        if args[0] == "exec":
            assert args[1] == broker
            assert "--describe" in args and "--reset-offsets" not in args
            committed, end = next(offsets)
            return f"sandbox-code-execution-v1 code-execution.requests.v1 0 {committed} {end} {end - committed} - - -"
        assert args[-1] == CONTAINER
        if args[0] == "inspect":
            return "healthy" if "start" in actions else "false"
        return ""

    monkeypatch.setattr(restart_recovery, "_docker", docker)
    for marker in ("stop.request", "probe.confirmed", "verdicts.confirmed"):
        (tmp_path / f"worker-{marker}").touch()
    restart_recovery._recover(PROJECT, tmp_path, Event(), "worker")
    assert actions == ["ps", "ps", "exec", "stop", "inspect", "exec", "start", "inspect", "exec"]
    assert (tmp_path / "worker-drained").is_file()
    evidence = json.loads((tmp_path / "worker-lag.json").read_text(encoding="utf-8"))
    assert (evidence["before"], evidence["stopped"], evidence["after"]) == (0, 8, 0)


@pytest.mark.parametrize(
    "row",
    [
        "overlay 16384 0 16384 0% {mount}",
        "tmpfs 32768 0 32768 0% {mount}",
        "tmpfs 16384 0 16384 0% /elsewhere",
    ],
)
def test_disk_recovery_rejects_unbounded_or_wrong_mount(monkeypatch, row):
    monkeypatch.setattr(restart_recovery, "_docker", lambda *args: row.format(mount=restart_recovery.DISK_MOUNT))

    with pytest.raises(RuntimeError, match="bounded outbox tmpfs"):
        restart_recovery._disk_free_kib(CONTAINER)


@pytest.mark.parametrize("observed_enospc", [True, False])
def test_disk_recovery_releases_only_the_filler(tmp_path, monkeypatch, observed_enospc):
    tasks = "c" * 64
    mount = restart_recovery.DISK_MOUNT
    commands = []
    free = iter([16384, 16352, 0, 16352])

    def docker(*args, timeout=15, include_stderr=False):
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={PROJECT}" in args
            return CONTAINER if args[-1] == "label=com.docker.compose.service=tasks-db" else tasks
        if args[0] == "logs":
            assert args[-1] == tasks and include_stderr
            if observed_enospc:
                return "insert execution request into outbox: could not extend file (SQLSTATE 53100)"
            return "insert execution request into outbox: unknown error"
        if args[2] == "df":
            return f"tmpfs 16384 0 {next(free)} 0% {mount}"
        assert args[:4] == ("exec", "--user", "postgres", CONTAINER)
        commands.append(args[4:])
        if args[4] == "psql":
            return "graded_pressure"
        if args[4] == "dd":
            raise CalledProcessError(1, args, stderr="dd: No space left on device")
        return ""

    monkeypatch.setattr(restart_recovery, "_docker", docker)
    (tmp_path / "disk-fill.request").touch()
    (tmp_path / "disk-rejection.confirmed").touch()
    if observed_enospc:
        restart_recovery._recover(PROJECT, tmp_path, Event(), "disk")
        evidence = json.loads((tmp_path / "disk-recovery-control.json").read_text(encoding="utf-8"))
        assert evidence["postgres_sqlstate"] == 53100
        assert (tmp_path / "disk-released").is_file()
    else:
        with pytest.raises(RuntimeError, match="did not report disk_full"):
            restart_recovery._recover(PROJECT, tmp_path, Event(), "disk")
        assert not (tmp_path / "disk-released").exists()

    assert commands[-2] == ("dd", "if=/dev/zero", f"of={mount}/filler", "bs=1048576", "count=16")
    assert commands[-1] == ("truncate", "-s", "0", "--", f"{mount}/filler")


def test_learning_recovery_uses_gateway_of_the_selected_project(monkeypatch):
    def docker(*args, **kwargs):
        if args[0] == "ps":
            assert f"label=com.docker.compose.project={PROJECT}" in args
            assert "label=com.docker.compose.service=api-gateway" in args
            return CONTAINER
        assert args == ("port", CONTAINER, "8081/tcp")
        return "127.0.0.1:19801"

    monkeypatch.setattr(restart_recovery, "_docker", docker)
    restart_recovery._check_fixture_gateway(PROJECT, "http://127.0.0.1:19801")
    with pytest.raises(ValueError, match="project's loopback Gateway"):
        restart_recovery._check_fixture_gateway(PROJECT, "http://127.0.0.1:19802")
