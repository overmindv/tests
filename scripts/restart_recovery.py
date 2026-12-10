from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic, monotonic_ns, sleep
from typing import NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

BACKLOG_BURST = 8
DISK_MOUNT = "/var/lib/postgresql/graded-outbox"
DISK_MIB = 16
_DISK_FILLER = f"{DISK_MOUNT}/filler"
_SERVICES = {"broker": "kafka", "db": "tasks-db", "worker": "sandbox", "disk": "tasks-db"}
_REQUEST_GROUP = "sandbox-code-execution-v1"
_REQUEST_TOPIC = "code-execution.requests.v1"


class Offsets(NamedTuple):
    committed: int
    end: int

    @property
    def lag(self) -> int:
        return self.end - self.committed


def _parse_offsets(output: str) -> Offsets | None:
    rows = [line.split() for line in output.splitlines()]
    rows = [row[2:6] for row in rows if row[:2] == [_REQUEST_GROUP, _REQUEST_TOPIC]]
    if not rows:
        return None
    if len(rows) != 1 or len(rows[0]) != 4 or rows[0][0] != "0":
        raise RuntimeError("Expected one request partition in the graded broker")
    committed, end, lag = rows[0][1:]
    if "-" in (committed, end, lag):
        return None
    if not all(re.fullmatch(r"[0-9]+", value) for value in (committed, end, lag)):
        raise RuntimeError("Invalid Kafka offsets")
    offsets = Offsets(int(committed), int(end))
    if offsets.lag != int(lag):
        raise RuntimeError("Kafka offset difference does not match lag")
    return offsets


def _docker(*args: str, timeout: int = 15, include_stderr: bool = False) -> str:
    result = subprocess.run(
        ["docker", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    return (result.stdout + result.stderr if include_stderr else result.stdout).strip()


def _wait_marker(path: Path, done: Event, timeout: int) -> bool:
    deadline = monotonic() + timeout
    while not done.is_set():
        if path.is_file():
            return True
        if monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for {path.name}")
        done.wait(0.2)
    return False


def _running_container(project: str, service: str) -> str:
    container = _docker(
        "ps",
        "--no-trunc",
        "--quiet",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        f"label=com.docker.compose.service={service}",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise RuntimeError(f"Expected exactly one running {service} container in the graded project")
    return container


def _wait_offsets(broker: str, done: Event, lag: int) -> Offsets:
    deadline = monotonic() + 35
    while not done.is_set() and monotonic() < deadline:
        output = _docker(
            "exec",
            broker,
            "/opt/kafka/bin/kafka-consumer-groups.sh",
            "--bootstrap-server",
            "localhost:9092",
            "--describe",
            "--offsets",
            "--group",
            _REQUEST_GROUP,
            "--timeout",
            "5000",
            timeout=12,
        )
        offsets = _parse_offsets(output)
        if offsets is not None and offsets.lag == lag:
            return offsets
        done.wait(0.5)
    raise RuntimeError(f"Did not observe Kafka request lag {lag}")


def _disk_free_kib(database: str) -> int:
    rows = _docker("exec", database, "df", "-kP", DISK_MOUNT).splitlines()
    row = rows[-1].split() if rows else []
    if len(row) != 6 or row[0] != "tmpfs" or row[1] != str(DISK_MIB * 1024) or row[-1] != DISK_MOUNT:
        raise RuntimeError("Expected the bounded outbox tmpfs before any write")
    return int(row[3])


def _prepare_outbox_disk(database: str) -> None:
    path = f"{DISK_MOUNT}/pg"
    _docker("exec", "--user", "postgres", database, "mkdir", "--", path)
    result = _docker(
        "exec",
        "--user",
        "postgres",
        database,
        "psql",
        "-qAtX",
        "--username=tasks",
        "--dbname=tasks",
        "--set=ON_ERROR_STOP=1",
        "-c",
        "SET lock_timeout = '5s'; SET statement_timeout = '8s'",
        "-c",
        f"CREATE TABLESPACE graded_pressure LOCATION '{path}'",
        "-c",
        "ALTER TABLE public.code_submission_outbox SET TABLESPACE graded_pressure",
        "-c",
        (
            "SELECT s.spcname FROM pg_class c JOIN pg_class t ON t.oid = c.reltoastrelid "
            "JOIN pg_tablespace s ON s.oid = c.reltablespace AND s.oid = t.reltablespace "
            "WHERE c.oid = 'public.code_submission_outbox'::regclass AND pg_relation_size(t.oid) < 32768"
        ),
        timeout=30,
    )
    if result != "graded_pressure":
        raise RuntimeError("Outbox payload storage is not in the expected small tablespace")


def _recover_disk(project: str, evidence: Path, done: Event) -> None:
    if not _wait_marker(evidence / "disk-fill.request", done, 300):
        return
    database = _running_container(project, "tasks-db")
    tasks = _running_container(project, "tasks")
    _disk_free_kib(database)
    _prepare_outbox_disk(database)
    before = _disk_free_kib(database)
    if before == 0:
        raise RuntimeError("Outbox disk is already full")
    try:
        try:
            _docker(
                "exec",
                "--user",
                "postgres",
                database,
                "dd",
                "if=/dev/zero",
                f"of={_DISK_FILLER}",
                "bs=1048576",
                f"count={DISK_MIB}",
            )
        except subprocess.CalledProcessError as exc:
            if "No space left on device" not in exc.stderr:
                raise
        if _disk_free_kib(database) != 0:
            raise RuntimeError("Outbox disk did not become full")
        full_at = monotonic_ns()
        (evidence / "disk-full").touch(exist_ok=False)
        if not _wait_marker(evidence / "disk-rejection.confirmed", done, 45):
            raise RuntimeError("Test ended before confirming the rejected write")
        logs = _docker("logs", "--since", "90s", "--tail", "250", tasks, include_stderr=True)
        if not any(
            "insert execution request into outbox" in line and "SQLSTATE 53100" in line for line in logs.splitlines()
        ):
            raise RuntimeError("Tasks did not report disk_full while writing the outbox")
    finally:
        _docker("exec", "--user", "postgres", database, "truncate", "-s", "0", "--", _DISK_FILLER)
    free = _disk_free_kib(database)
    if free == 0:
        raise RuntimeError("Outbox disk still full after releasing the fixture")
    result = {
        "capacity_kib": DISK_MIB * 1024,
        "free_before_kib": before,
        "free_during_kib": 0,
        "free_after_kib": free,
        "postgres_sqlstate": 53100,
        "full_to_released_ms": round((monotonic_ns() - full_at) / 1e6, 1),
    }
    (evidence / "disk-recovery-control.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (evidence / "disk-released").touch(exist_ok=False)


def _recover(project: str, evidence: Path, done: Event, target: str) -> None:
    if target == "disk":
        _recover_disk(project, evidence, done)
        return
    if not _wait_marker(evidence / f"{target}-stop.request", done, 300):
        return
    service = _SERVICES[target]
    container = _running_container(project, service)
    broker = _running_container(project, "kafka") if target == "worker" else None
    before = _wait_offsets(broker, done, 0) if broker else None
    queued = None

    try:
        _docker("stop", "--time", "10", container, timeout=20)
        if _docker("inspect", "--format", "{{.State.Running}}", container) != "false":
            raise RuntimeError(f"{service} did not stop")
        down = monotonic_ns()
        (evidence / f"{target}-stopped").touch(exist_ok=False)
        if not _wait_marker(evidence / f"{target}-probe.confirmed", done, 45):
            raise RuntimeError(f"Test ended without confirming the {service} outage probe")
        if broker and before is not None:
            queued = _wait_offsets(broker, done, BACKLOG_BURST)
            if queued.committed != before.committed or queued.end != before.end + BACKLOG_BURST:
                raise RuntimeError("Kafka request offsets do not match the controlled burst")
    finally:
        restart = monotonic_ns()
        _docker("start", container)

    deadline = monotonic() + 60
    while _docker("inspect", "--format", "{{.State.Health.Status}}", container) != "healthy":
        if monotonic() >= deadline:
            raise RuntimeError(f"{service} did not become healthy after restart")
        sleep(0.5)
    measurements = {
        "stopped_to_start_ms": round((restart - down) / 1e6, 1),
        "start_to_healthy_ms": round((monotonic_ns() - restart) / 1e6, 1),
    }
    (evidence / f"{target}-recovery-control.json").write_text(json.dumps(measurements, indent=2), encoding="utf-8")
    (evidence / f"{target}-ready").touch(exist_ok=False)
    if broker and before is not None and queued is not None:
        if not _wait_marker(evidence / "worker-verdicts.confirmed", done, 125):
            raise RuntimeError("Test ended before observing the queued verdicts")
        drained = _wait_offsets(broker, done, 0)
        if drained.end != queued.end:
            raise RuntimeError("Kafka request end offset changed after the burst")
        backlog = {
            "before": before.lag,
            "stopped": queued.lag,
            "after": drained.lag,
            "start_to_zero_lag_observation_ms": round((monotonic_ns() - restart) / 1e6, 1),
        }
        (evidence / "worker-lag.json").write_text(json.dumps(backlog, indent=2), encoding="utf-8")
        (evidence / "worker-drained").touch(exist_ok=False)


def _learning_offsets(broker: str, done: Event, group: str) -> None:
    topic = "learning.outcome.v1"
    deadline = monotonic() + 25
    while not done.is_set() and monotonic() < deadline:
        status = _docker(
            "exec", broker, "/opt/kafka/bin/kafka-consumer-groups.sh",
            "--bootstrap-server", "localhost:9092", "--describe", "--offsets",
            "--group", group, "--timeout", "5000", timeout=12, include_stderr=True,
        )
        for line in status.splitlines():
            columns = line.split()
            if columns[:3] == [group, topic, "0"] and columns[3:6] == ["4", "4", "0"]:
                return
        done.wait(0.25)
    raise RuntimeError(f"Learning outcome replay did not drain for {group}")


def _replay_learning_outcomes(project: str, evidence: Path, done: Event) -> None:
    if not _wait_marker(evidence / "broker-replay.request", done, 90):
        return
    broker = _running_container(project, "kafka")
    database = _running_container(project, "recommendations-db")
    replay = json.loads((evidence / "broker-replay.request").read_text(encoding="utf-8"))
    if replay.keys() != {"accepted", "earlier"} or any(
        not isinstance(value, str) or str(UUID(value)) != value for value in replay.values()
    ) or replay["accepted"] == replay["earlier"]:
        raise RuntimeError("Invalid fixture submission IDs")
    topic_args = ("--bootstrap-server", "localhost:9092", "--topic", "learning.outcome.v1")
    original = _docker(
        "exec", broker, "/opt/kafka/bin/kafka-console-consumer.sh", *topic_args,
        "--from-beginning", "--max-messages", "2", "--timeout-ms", "8000",
        "--property", "print.key=true", "--property", "key.separator=|",
    )
    records = [row for row in original.splitlines() if re.fullmatch(r"[a-f0-9-]{36}\|\{.*\}", row)]
    if len(records) != 2 or {row.partition("|")[0] for row in records} != set(replay.values()):
        raise RuntimeError("Expected exactly two original fixture outcomes")
    payload = "\n".join(reversed(records)) + "\n"
    producer = subprocess.run(
        ["docker", "exec", "-i", broker, "/opt/kafka/bin/kafka-console-producer.sh",
         *topic_args, "--property", "parse.key=true", "--property", "key.separator=|", "--producer-property", "acks=all"],
        input=payload, capture_output=True, text=True, timeout=15,
    )
    if producer.returncode != 0:
        raise RuntimeError("Could not replay fixture outcomes")
    for group in ("rating-solve-v1", "recommendations-learning-evidence-v1"):
        _learning_offsets(broker, done, group)

    def query(statement: str) -> str:
        return _docker(
            "exec", database, "sh", "-ec",
            'exec psql -qAtX --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" -c "$1"',
            "_", statement,
        )

    if query(
        "SELECT count(*) FROM learning_evidence_rejections "
        "WHERE topic='learning.outcome.v1' AND partition=0 AND message_offset IN (2,3)"
    ) != "0":
        raise RuntimeError("Recommendations rejected a replayed fixture outcome")
    counts = {}
    for label, verdict in (("accepted", "accepted"), ("earlier", "wrong_answer")):
        submission = replay[label]
        count, has_projection = query(
            f"SELECT (SELECT count(*) FROM learning_outcome_history WHERE submission_id='{submission}'), "
            "EXISTS (SELECT 1 FROM learning_task_outcomes o JOIN learning_outcome_history h "
            "ON h.event_id=o.event_id JOIN learning_evidence_inbox i ON i.event_id=o.event_id AND i.source='tasks' "
            f"WHERE o.submission_id='{submission}' AND o.verdict='{verdict}')"
        ).split("|")
        if has_projection != "t":
            raise RuntimeError("Expected outcome is absent from the learning evidence")
        counts[f"{label}_outcomes"] = int(count)
    pending = evidence / "broker-replay-result.tmp"
    pending.write_text(json.dumps(counts), encoding="utf-8")
    pending.rename(evidence / "broker-replayed")


@contextmanager
def restart_recovery(project: str, evidence: Path, target: str):
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Recovery requires an isolated graded project")
    if target not in _SERVICES and target != "learning":
        raise ValueError("Unsupported graded recovery target")
    done = Event()
    failures = []

    service_target = "broker" if target == "learning" else target

    def control():
        try:
            _recover(project, evidence, done, service_target)
            if target == "learning":
                _replay_learning_outcomes(project, evidence, done)
        except Exception as exc:
            failures.append(exc)
            (evidence / f"{service_target}-recovery.failed").touch(exist_ok=True)

    worker = Thread(target=control, name=f"graded-{target}-recovery")
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()
    if failures:
        raise RuntimeError(f"{target} recovery controller failed") from failures[0]


def _check_fixture_gateway(project: str, url: str) -> None:
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Recovery requires an isolated graded project")
    address = urlsplit(url)
    if (
        address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost"}
        or address.port is None or address.path not in {"", "/"} or address.query or address.fragment
        or address.username is not None
    ):
        raise ValueError("BASE_URL must point to the loopback port of the fixture Gateway")
    gateway = _running_container(project, "api-gateway")
    publications = _docker("port", gateway, "8081/tcp").splitlines()
    if f"127.0.0.1:{address.port}" not in publications:
        raise ValueError("BASE_URL must use the named project's loopback Gateway binding")


def run_learning_recovery() -> int:
    parser = argparse.ArgumentParser(description="Exercise learning outcome recovery on a disposable stack")
    parser.add_argument("--project", required=True, help="Name of the isolated Docker project")
    args = parser.parse_args()
    if os.getenv("OVM_E2E_ISOLATED_STACK") != "1":
        parser.error("OVM_E2E_ISOLATED_STACK=1 is required")
    _check_fixture_gateway(args.project, os.environ["BASE_URL"])
    with tempfile.TemporaryDirectory(prefix="ovm-learning-recovery-") as directory:
        env = {**os.environ, "OVM_EVENT_RECOVERY_E2E": "1", "OVM_EVENT_RECOVERY_DIR": directory}
        with restart_recovery(args.project, Path(directory), "learning"):
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "tests/test_event_recovery.py"], env=env, check=False, timeout=275,
            )
        if result.returncode == 0 and not (Path(directory) / "broker-replayed").is_file():
            raise RuntimeError("Event recovery did not run")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(run_learning_recovery())
