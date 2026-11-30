from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic, monotonic_ns, sleep
from typing import NamedTuple

BACKLOG_BURST = 8
_SERVICES = {"broker": "kafka", "db": "tasks-db", "worker": "sandbox"}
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


def _docker(*args: str, timeout: int = 15) -> str:
    return subprocess.run(
        ["docker", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    ).stdout.strip()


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


def _recover(project: str, evidence: Path, done: Event, target: str) -> None:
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


@contextmanager
def restart_recovery(project: str, evidence: Path, target: str):
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Recovery requires an isolated graded project")
    if target not in _SERVICES:
        raise ValueError("Unsupported graded recovery target")
    done = Event()
    failures = []

    def control():
        try:
            _recover(project, evidence, done, target)
        except Exception as exc:
            failures.append(exc)
            (evidence / f"{target}-recovery.failed").touch(exist_ok=True)

    worker = Thread(target=control, name=f"graded-{target}-recovery")
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()
    if failures:
        raise RuntimeError(f"{target} recovery controller failed") from failures[0]
