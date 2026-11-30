from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic, monotonic_ns, sleep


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


def _recover(project: str, evidence: Path, done: Event) -> None:
    if not _wait_marker(evidence / "broker-stop.request", done, 300):
        return
    broker = _docker(
        "ps",
        "--no-trunc",
        "--quiet",
        "--filter",
        f"label=com.docker.compose.project={project}",
        "--filter",
        "label=com.docker.compose.service=kafka",
    )
    if not re.fullmatch(r"[0-9a-f]{64}", broker):
        raise RuntimeError("Expected exactly one running Kafka container in the graded project")

    try:
        _docker("stop", "--time", "10", broker, timeout=20)
        if _docker("inspect", "--format", "{{.State.Running}}", broker) != "false":
            raise RuntimeError("Kafka did not stop")
        down = monotonic_ns()
        (evidence / "broker-stopped").touch(exist_ok=False)
        if not _wait_marker(evidence / "broker-queue.confirmed", done, 45):
            raise RuntimeError("Test ended without confirming an accepted queued submission")
    finally:
        restart = monotonic_ns()
        _docker("start", broker)

    deadline = monotonic() + 60
    while _docker("inspect", "--format", "{{.State.Health.Status}}", broker) != "healthy":
        if monotonic() >= deadline:
            raise RuntimeError("Kafka did not become healthy after restart")
        sleep(0.5)
    measurements = {
        "stopped_to_start_ms": round((restart - down) / 1e6, 1),
        "start_to_healthy_ms": round((monotonic_ns() - restart) / 1e6, 1),
    }
    (evidence / "broker-recovery-control.json").write_text(json.dumps(measurements, indent=2), encoding="utf-8")
    (evidence / "broker-ready").touch(exist_ok=False)


@contextmanager
def broker_recovery(project: str, evidence: Path):
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Broker recovery requires an isolated graded project")
    done = Event()
    failures = []

    def control():
        try:
            _recover(project, evidence, done)
        except Exception as exc:
            failures.append(exc)
            (evidence / "broker-recovery.failed").touch(exist_ok=True)

    worker = Thread(target=control, name="graded-broker-recovery")
    worker.start()
    try:
        yield
    finally:
        done.set()
        worker.join()
    if failures:
        raise RuntimeError("Broker recovery controller failed") from failures[0]
