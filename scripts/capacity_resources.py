from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

SAMPLE_INTERVAL = 2
MAX_SNAPSHOTS = 180
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGT]?i?B)")
_UNITS = {"B": 1, **{f"{unit}iB": 1024**i for i, unit in enumerate("KMGT", 1)}}


def _command(*args: str) -> list[str]:
    return subprocess.run(
        ["docker", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
        encoding="utf-8",
    ).stdout.splitlines()


def _snapshot(project: str) -> list[tuple[str, float, int]]:
    containers = {
        container: service
        for row in _command(
            "ps",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            '{{.ID}}\t{{.Label "com.docker.compose.service"}}',
        )
        for container, service in [row.split("\t", 1)]
        if re.fullmatch("[0-9a-f]{64}", container) and re.fullmatch("[a-z0-9-]+", service)
    }
    if not containers:
        return []
    measurements = []
    for row in _command(
        "stats", "--no-trunc", "--no-stream", "--format", "{{.ID}}\t{{.CPUPerc}}\t{{.MemUsage}}", *containers
    ):
        container, cpu, memory = row.split("\t", 2)
        size = _SIZE.fullmatch(memory.partition("/")[0].strip())
        if container not in containers or size is None or size[2] not in _UNITS:
            continue
        if re.fullmatch(r"\d+(?:\.\d+)?%", cpu):
            measurements.append((containers[container], float(cpu[:-1]), int(float(size[1]) * _UNITS[size[2]])))
    return measurements


@contextmanager
def sample_resources(project: str, path: Path):
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Capacity sampling requires an isolated graded project")
    stop = Event()
    peaks: dict[str, dict[str, float | int]] = {}
    errors = 0

    def collect():
        nonlocal errors
        for _ in range(MAX_SNAPSHOTS):
            if stop.is_set():
                break
            try:
                rows = _snapshot(project)
            except (OSError, ValueError, subprocess.SubprocessError):
                errors += 1
            else:
                for service, cpu, memory in rows:
                    peak = peaks.setdefault(service, {"samples": 0, "peak_cpu_percent": 0, "peak_memory_bytes": 0})
                    peak["samples"] += 1
                    peak["peak_cpu_percent"] = max(peak["peak_cpu_percent"], cpu)
                    peak["peak_memory_bytes"] = max(peak["peak_memory_bytes"], memory)
            if stop.wait(SAMPLE_INTERVAL):
                break

    sampler = Thread(target=collect, name="graded-resource-sampler")
    sampler.start()
    try:
        yield
    finally:
        stop.set()
        sampler.join()
        path.write_text(
            json.dumps({"scope": "compose_test_run", "sampling_errors": errors, "services": peaks}, indent=2),
            encoding="utf-8",
        )
