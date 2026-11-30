from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from time import monotonic, monotonic_ns, sleep

_SERVICES = {"broker": "kafka", "db": "tasks-db"}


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


def _recover(project: str, evidence: Path, done: Event, target: str) -> None:
    if not _wait_marker(evidence / f"{target}-stop.request", done, 300):
        return
    service = _SERVICES[target]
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

    try:
        _docker("stop", "--time", "10", container, timeout=20)
        if _docker("inspect", "--format", "{{.State.Running}}", container) != "false":
            raise RuntimeError(f"{service} did not stop")
        down = monotonic_ns()
        (evidence / f"{target}-stopped").touch(exist_ok=False)
        if not _wait_marker(evidence / f"{target}-probe.confirmed", done, 45):
            raise RuntimeError(f"Test ended without confirming the {service} outage probe")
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
