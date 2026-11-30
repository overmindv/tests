"""Select published images for the isolated graded fixture and verify the run."""

from __future__ import annotations

import json
import re
from pathlib import Path
from xml.etree import ElementTree

if __package__:
    from .release_stack import CANDIDATE_REGISTRY, Release, command, inspect_images, unique, validate_manifest
else:
    from release_stack import CANDIDATE_REGISTRY, Release, command, inspect_images, unique, validate_manifest

_ROLE_SERVICES = {
    "api-gateway": ("api-gateway", "browser-gateway"),
    "users": ("users", "users-migrate"),
    "tasks": ("tasks", "tasks-migrate"),
    "entities": ("entities", "entities-migrate"),
    "recommendations": ("recommendations", "recommendations-migrate"),
    "content": ("content", "content-migrate"),
    "media": ("media", "media-migrate"),
    "sandbox": ("sandbox",),
    "gojudge": ("gojudge", "gojudge-compiler"),
    "postgres": ("users-db", "tasks-db", "entities-db", "recommendations-db", "media-db", "content-db"),
    "kafka": ("kafka", "kafka-topics"),
    "minio": ("minio", "suite-bucket", "media-buckets"),
    "clamav": ("clamav",),
}
_INSPECT_FORMAT = (
    '{"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"image_id":{{json .Image}}}'
)


def load_release(path: Path) -> Release:
    with path.open(encoding="utf-8") as manifest:
        return validate_manifest(json.load(manifest, object_pairs_hook=unique), CANDIDATE_REGISTRY)


def service_overrides(release: Release) -> dict:
    return {
        name: {"image": release.reference(role), "platform": "linux/amd64", "pull_policy": "never"}
        for role, names in _ROLE_SERVICES.items()
        for name in names
    }


def validate_release_stack(services: dict, expected: dict) -> None:
    if services.keys() - {"test"} != expected.keys() or "test" not in services:
        raise RuntimeError("Unexpected services in the graded release")
    for name, spec in expected.items():
        if "build" in services[name] or any(services[name].get(key) != value for key, value in spec.items()):
            raise RuntimeError(f"{name}: graded release image configuration changed")


def prepare_images(release: Release) -> dict:
    roles = {role: {"image": release.reference(role)} for role in _ROLE_SERVICES}
    for role, spec in roles.items():
        ref = spec["image"]
        try:
            command(["docker", "image", "inspect", "--format", "{{.Id}}", ref])
        except ValueError:
            try:
                command(["docker", "pull", "--platform", "linux/amd64", ref], timeout=240)
            except ValueError as error:
                raise RuntimeError(f"Cannot pull graded release image for {role}") from error
    inspected = inspect_images(roles, release)
    return {name: inspected[role] for role, names in _ROLE_SERVICES.items() for name in names}


def verify_observed_images(project: str, expected: dict, rows: list[dict]) -> dict:
    observed = {}
    for row in rows:
        name = row["service"]
        if row["project"] != project or name not in expected or name in observed:
            raise RuntimeError("Unexpected container in the graded release project")
        if row["image_id"] != expected[name]["id"]:
            raise RuntimeError(f"{name}: running image differs from the release")
        observed[name] = expected[name]
    if observed.keys() != expected.keys():
        raise RuntimeError("Missing containers in the graded release project")
    return observed


def observe_images(project: str, expected: dict) -> dict:
    if not re.fullmatch(r"ovm-graded-[0-9a-f]{16}", project):
        raise ValueError("Expected an isolated graded release project")
    ids = command(
        ["docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}"]
    ).split()
    if not ids or len(ids) != len(expected) or any(not re.fullmatch(r"[0-9a-f]{64}", cid) for cid in ids):
        raise RuntimeError("Unexpected container list for the graded release")
    raw = command(["docker", "inspect", "--format", _INSPECT_FORMAT, *ids])
    rows = [json.loads(line) for line in raw.splitlines() if line]
    return verify_observed_images(project, expected, rows)


def verify_scenarios(path: Path, expected: tuple[str, ...]) -> None:
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise RuntimeError("Missing or oversized graded release test report")
    cases = ElementTree.parse(path).findall(".//testcase")
    if sorted(case.get("name", "") for case in cases) != sorted(expected) or any(
        case.find(name) is not None for case in cases for name in ("failure", "error", "skipped")
    ):
        raise RuntimeError("The required graded release scenarios did not all pass")
