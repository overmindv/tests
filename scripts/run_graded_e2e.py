from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import tarfile
import tempfile
from contextlib import nullcontext
from ipaddress import IPv4Network
from pathlib import Path
from typing import Any

import yaml

if __package__:
    from . import graded_activity, graded_kafka, graded_suites
    from .capacity_resources import sample_resources
    from .check_evidence import verify_evidence
    from .checked_output import run_checked_output
    from .graded_release import (
        load_release,
        observe_images,
        prepare_images,
        release_scenarios,
        service_overrides,
        validate_release_stack,
        verify_scenarios,
    )
    from .restart_recovery import BACKLOG_BURST, DISK_MIB, DISK_MOUNT, restart_recovery
else:
    import graded_activity
    import graded_kafka
    import graded_suites
    from capacity_resources import sample_resources
    from check_evidence import verify_evidence
    from checked_output import run_checked_output
    from graded_release import (
        load_release,
        observe_images,
        prepare_images,
        release_scenarios,
        service_overrides,
        validate_release_stack,
        verify_scenarios,
    )
    from restart_recovery import BACKLOG_BURST, DISK_MIB, DISK_MOUNT, restart_recovery

ROOT = Path(__file__).resolve().parents[1]
LOCAL_ENDPOINTS = ("unix://", "npipe://")
SERVICE_IMAGES = {
    "GATEWAY": ("api-gateway", "api-gateway", "Dockerfile"),
    "TASKS": ("tasks", "tasks", "Dockerfile"),
    "USERS": ("users", "users", "Dockerfile"),
    "ENTITIES": ("entities", "entities", "Dockerfile"),
    "RECOMMENDATIONS": ("recommendations", "recommendations", "Dockerfile"),
    "MEDIA": ("media", "media", "Dockerfile"),
    "CONTENT": ("content", "content", "Dockerfile"),
    "WORKER": ("worker", "sandbox", "deployments/docker/Dockerfile.worker"),
    "JUDGE": ("judge", "sandbox", "deployments/docker/Dockerfile.gojudge-runtime"),
}
_JUDGES = {"gojudge", "gojudge-compiler"}
_INLINE_CONFIGS = {
    "sandbox": {
        "sandbox-graded": "/etc/sandbox-graded.yaml",
        "sandbox-graded-languages": "/etc/sandbox-graded-languages.yaml",
    },
    "clamav": {
        "media-clamd-conf": "/fixture/clamd.conf",
        "media-clamd-signature": "/fixture/fixture.ndb",
    },
}


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def require_local_docker() -> None:
    endpoint = output("docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}')
    explicit = os.environ.get("DOCKER_HOST", endpoint)
    if not endpoint.startswith(LOCAL_ENDPOINTS) or not explicit.startswith(LOCAL_ENDPOINTS):
        raise SystemExit("Graded E2E requires a local Docker context")
    if output("docker", "info", "--format", "{{.OSType}}") != "linux":
        raise SystemExit("Graded E2E requires Linux containers")


def archive_source(workspace: Path, run_dir: Path, repo: str, sha: str, *paths: str) -> None:
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise SystemExit(f"Expected a full Git SHA for {repo}")
    source = workspace / repo
    remote = output("git", "-C", str(source), "remote", "get-url", "origin")
    if remote.removesuffix(".git") not in (
        f"https://github.com/overmindv/{repo}",
        f"git@github.com:overmindv/{repo}",
    ):
        raise SystemExit(f"Expected overmindv/{repo} in {source}")
    subprocess.run(["git", "-C", str(source), "merge-base", "--is-ancestor", sha, "origin/main"], check=True)
    archive = run_dir / f"{repo}.tar"
    subprocess.run(
        ["git", "-C", str(source), "-c", "core.autocrlf=false", "archive", "-o", str(archive), sha, *paths],
        check=True,
    )
    with tarfile.open(archive) as snapshot:
        snapshot.extractall(run_dir / repo, filter="data")


def build_images(workspace: Path, run_dir: Path, *, kafka_tls: bool = False) -> tuple[dict[str, str], dict[str, str]]:
    entries = json.loads((ROOT / "ci/graded-refs.json").read_text(encoding="utf-8"))
    refs = {item["repository"]: item["revision"] for item in entries}
    if len(entries) != len(refs) or set(refs) != {repo for _, repo, _ in SERVICE_IMAGES.values()}:
        raise SystemExit("graded-refs.json does not match the service list")
    service_images = SERVICE_IMAGES.copy()
    if kafka_tls:
        refs.update(graded_kafka.SOURCE_REVISIONS)
        service_images["FEED"] = ("feed", "feed", "Dockerfile")
    for repo, sha in refs.items():
        archive_source(workspace, run_dir, repo, sha)
    images = {}
    for variable, (name, repo, dockerfile) in service_images.items():
        sha = refs[repo]
        context = run_dir / repo
        tag = f"ovm257-test/{name}:{sha[:7]}"
        subprocess.run(
            [
                "docker",
                "build",
                "--label",
                f"org.opencontainers.image.revision={sha}",
                "-t",
                tag,
                "-f",
                str(context / dockerfile),
                str(context),
            ],
            check=True,
        )
        images[f"GRADED_{variable}_IMAGE"] = output("docker", "image", "inspect", "--format", "{{.Id}}", tag)
    return refs, images


def sqlite_manifest(path: Path) -> str:
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    sqlite = [language for language in manifest["languages"] if language["id"] == "sqlite"]
    if len(sqlite) != 1:
        raise RuntimeError("Expected one SQLite runtime in the Sandbox manifest")
    sqlite[0]["enabled"] = True
    return yaml.safe_dump(manifest, sort_keys=False)


def validate_stack(
    model: dict[str, Any], evidence: Path, *, kafka_files: dict[str, str] | None = None,
    suite_files: dict[str, str] | None = None,
) -> None:
    networks = model["networks"]
    if set(networks) != {"default", "judge"} or any(
        network.get("internal") is not True or network.get("external") for network in networks.values()
    ):
        raise RuntimeError("Graded E2E networks must be private to the project")
    if model.get("volumes"):
        raise RuntimeError("Graded E2E cannot use persistent volumes")
    config_targets = {name: mounts.copy() for name, mounts in _INLINE_CONFIGS.items()}
    if suite_files:
        config_targets.update(graded_suites.CONFIGS)
    if kafka_files:
        for name, mounts in graded_kafka.CONFIGS.items():
            config_targets.setdefault(name, {}).update(mounts)
    allowed_configs = {source for mounts in config_targets.values() for source in mounts}
    files = {**(kafka_files or {}), **(suite_files or {})}
    for name, source in model.get("configs", {}).items():
        if name in files:
            if (set(source) - {"name", "file"} or "file" not in source
                    or Path(source["file"]).resolve() != Path(files[name]).resolve()):
                kind = "Kafka" if name in (kafka_files or {}) else "MinIO"
                raise RuntimeError(f"Unexpected {kind} fixture config file")
        elif name not in allowed_configs or not source.get("content") or set(source) - {"name", "content"}:
            raise RuntimeError("Graded E2E config must be inline")
    for name, service in model["services"].items():
        environment = service.get("environment") or {}
        if "RECOMMENDATIONS_SERVICE_TOKEN" in environment and name not in {
            "recommendations", "api-gateway", "test",
        }:
            raise RuntimeError(f"Unexpected Recommendations credential in {name}")
        if "CONTENT_GRPC_SERVICE_TOKEN" in environment and name not in {"content", "api-gateway"}:
            raise RuntimeError(f"Unexpected Content credential in {name}")
        if any(
            service.get(key) for key in ("ports", "container_name", "network_mode", "pid", "ipc", "devices", "cap_add")
        ):
            raise RuntimeError(f"Unexpected host access in graded E2E service {name}")
        if name in _JUDGES:
            if (
                service.get("privileged") is not True
                or service.get("read_only") is not True
                or set(service.get("networks", ())) != {"judge"}
                or service.get("environment")
                or service.get("secrets")
            ):
                raise RuntimeError(f"Unsafe runtime configuration in {name}")
        elif service.get("privileged"):
            raise RuntimeError(f"Only the judge can be privileged, not {name}")
        for source in service.get("configs", ()):
            expected = config_targets.get(name, {}).get(source["source"])
            if expected is None or expected != source.get("target"):
                raise RuntimeError(f"Unexpected config mount in graded E2E service {name}")
        for mount in service.get("volumes", ()):
            if not (
                name == "test"
                and mount["type"] == "bind"
                and mount["target"] == "/evidence"
                and Path(mount["source"]).resolve() == evidence.resolve()
                and mount.get("bind", {}).get("create_host_path") is False
            ):
                raise RuntimeError(f"Unexpected mount in graded E2E service {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run graded submissions on an isolated local stack")
    parser.add_argument("--workspace", type=Path, default=ROOT.parent, help="Directory with Overmindv Git clones")
    parser.add_argument("--release-manifest", type=Path, help="Use published candidate images instead of building services")
    parser.add_argument(
        "--production-suites", action="store_true", help="Use the pinned Infra MinIO bootstrap and suite policies",
    )
    workload = parser.add_mutually_exclusive_group()
    workload.add_argument("--kafka-tls", action="store_true", help="Run Python/Go with named clients and no plaintext listener")
    workload.add_argument("--capacity", action="store_true", help="Run the bounded workload instead of the default scenarios")
    workload.add_argument("--broker-recovery", action="store_true", help="Restart Kafka in the isolated graded stack")
    workload.add_argument("--db-recovery", action="store_true", help="Restart the Tasks DB in the isolated graded stack")
    workload.add_argument("--backlog", action="store_true", help="Measure the request lag across a Sandbox restart")
    workload.add_argument("--disk-recovery", action="store_true", help="Fill only a bounded test outbox tablespace")
    workload.add_argument("--pilot-course", action="store_true", help="Import the approved course in an isolated catalog")
    parser.add_argument(
        "--subnets", type=IPv4Network, nargs=2, metavar=("DEFAULT", "JUDGE"),
        help="Set private IPv4 subnets if Docker's default address pools are exhausted",
    )
    args = parser.parse_args()
    if args.production_suites and not args.release_manifest:
        parser.error("--production-suites requires --release-manifest")
    if args.release_manifest and args.kafka_tls:
        parser.error("--kafka-tls requires the source-built fixture")
    if args.release_manifest and args.pilot_course:
        parser.error("--pilot-course requires the source-built fixture")
    if args.release_manifest and (args.broker_recovery or args.db_recovery or args.backlog or args.disk_recovery):
        parser.error("--release-manifest supports the Python/Go suite and --capacity")
    if args.subnets is not None:
        default, judge = args.subnets
        private = [IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
        if default.overlaps(judge) or not all(any(net.subnet_of(pool) for pool in private) for net in args.subnets):
            parser.error("--subnets requires two distinct, non-overlapping private IPv4 ranges")
    require_local_docker()
    run_dir = Path(tempfile.mkdtemp(prefix="overmindv-graded-"))
    evidence = run_dir / "evidence"
    evidence.mkdir()
    print(f"Evidence: {evidence}", flush=True)
    workspace = args.workspace.resolve()
    release = load_release(args.release_manifest) if args.release_manifest else None
    release_services = service_overrides(release) if release else {}
    languages_path = run_dir / "sandbox/configs/languages.yaml"
    if release:
        refs = release.sources
        archive_source(workspace, run_dir, "sandbox", refs["sandbox"], "configs/languages.yaml")
        archive_source(
            workspace, run_dir, "media", refs["media"],
            "internal/worker/testdata/clamd.conf", "internal/worker/testdata/fixture.ndb",
        )
        images = {
            f"GRADED_{variable}_IMAGE": release.reference("gojudge" if variable == "JUDGE" else repo)
            for variable, (_, repo, _) in SERVICE_IMAGES.items()
        }
        languages = languages_path.read_text(encoding="utf-8")
    else:
        refs, images = build_images(workspace, run_dir, kafka_tls=args.kafka_tls)
        languages = sqlite_manifest(languages_path)
    (evidence / "images.json").write_text(json.dumps({"sources": refs, "images": images}, indent=2), encoding="utf-8")
    if args.pilot_course:
        fixture = run_dir / "entities/examples/pilot/algorithms-learning-metadata.json"
        archive_source(workspace, run_dir, "entities", refs["entities"], "examples/pilot/algorithms-learning-metadata.json")
        (evidence / "course-pilot-input.json").write_bytes(fixture.read_bytes())
    env_file = run_dir / "compose.env"
    env_file.touch()
    credentials = {
        f"GRADED_{key}": secrets.token_hex(24)
        for key in (
            "USERS_PASSWORD",
            "TASKS_PASSWORD",
            "ENTITIES_PASSWORD",
            "ENTITIES_GATEWAY_TOKEN",
            "RECOMMENDATIONS_PASSWORD",
            "RECOMMENDATIONS_SERVICE_TOKEN",
            "JWT",
            "S3_ROOT",
            "S3_READER",
            "S3_WRITER",
            "TASK_HUNTER_TOKEN",
            "TASK_HUNTER_INGEST_TOKEN",
            "MEDIA_TOKEN",
            "MEDIA_USERS_TOKEN",
            "MEDIA_PASSWORD",
            "MEDIA_S3_SECRET",
            "CONTENT_PASSWORD",
            "CONTENT_TOKEN",
            "FEED_TOKEN",
            "FEED_PASSWORD",
        )
    }
    credentials["GRADED_ADMIN_PASSWORD"] = "Aa9!" + secrets.token_urlsafe(24)
    if args.production_suites:
        archive_source(workspace, run_dir, "infra", refs["infra"], *graded_suites.SOURCE_PATHS)
        for key in ("S3_ROOT", "S3_READER", "S3_WRITER", "S3_ARTIFACTS", "MEDIA_S3_SECRET"):
            credentials[f"GRADED_{key}"] = secrets.token_hex(20)
    scanner_fixtures = run_dir / "media/internal/worker/testdata"
    env = {
        **os.environ,
        **images,
        "GRADED_LANGUAGES_MANIFEST": languages,
        "GRADED_MEDIA_CLAMD_CONF": (scanner_fixtures / "clamd.conf").read_text(encoding="utf-8"),
        "GRADED_MEDIA_CLAMD_SIGNATURE": (scanner_fixtures / "fixture.ndb").read_text(encoding="utf-8"),
        **credentials,
        "GRADED_EVIDENCE_DIR": str(evidence),
    }
    kafka_overrides, kafka_values, kafka_secrets = {}, {}, []
    if args.kafka_tls:
        archive_source(workspace, run_dir, "infra", graded_kafka.INFRA_REVISION, *graded_kafka.SOURCE_PATHS)
        kafka_overrides, kafka_values, kafka_secrets = graded_kafka.prepare(run_dir / "infra", run_dir / "kafka")
        env.update(kafka_values)
    project = "ovm-graded-" + secrets.token_hex(8)
    if output("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"):
        raise SystemExit("The generated Compose project already exists")
    compose = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-p",
        project,
        "-f",
        str(ROOT / "ci/graded.compose.yml"),
    ]
    overrides = {"services": {name: spec.copy() for name, spec in release_services.items()}} if release else {}
    if args.kafka_tls:
        overrides.update(kafka_overrides)
    if args.production_suites:
        suite_overrides = graded_suites.prepare(run_dir / "infra", credentials)
        overrides["configs"] = suite_overrides["configs"]
        for name, spec in suite_overrides["services"].items():
            overrides["services"].setdefault(name, {}).update(spec)
    if args.subnets is not None:
        overrides["networks"] = {
            name: {"ipam": {"config": [{"subnet": str(subnet)}]}}
            for name, subnet in zip(("default", "judge"), args.subnets, strict=True)
        }
    if args.capacity or args.backlog:
        overrides.setdefault("services", {}).setdefault("sandbox", {}).setdefault("environment", {}).update(
            {"SANDBOX_MAX_IN_FLIGHT": "2"},
        )
    if args.db_recovery:
        # Keep data across restarts of this test container instead of using its default tmpfs.
        overrides["services"] = {"tasks-db": {"environment": {"PGDATA": "/var/lib/postgresql/graded-recovery"}}}
    if args.disk_recovery:
        mount = f"{DISK_MOUNT}:size={DISK_MIB * 1024 * 1024},mode=0700,uid=70,gid=70"
        overrides["services"] = {"tasks-db": {"tmpfs": [mount]}}
    if overrides:
        override = run_dir / "overrides.json"
        override.write_text(json.dumps(overrides), encoding="utf-8")
        compose.extend(("-f", str(override)))
    model = json.loads(subprocess.check_output([*compose, "--profile", "test", "config", "--format", "json"], env=env))
    validate_stack(
        model, evidence, kafka_files=graded_kafka.config_files(kafka_values) if args.kafka_tls else None,
        suite_files=graded_suites.config_files(run_dir / "infra") if args.production_suites else None,
    )
    if args.production_suites:
        graded_suites.validate(model, run_dir / "infra", credentials)
    if args.kafka_tls:
        graded_kafka.validate(model, kafka_values)
    if release:
        validate_release_stack(model["services"], release_services)
        tests_commit = output("git", "-C", str(ROOT), "rev-parse", "HEAD")
        tests_dirty = bool(output("git", "-C", str(ROOT), "status", "--porcelain"))
        expected_images = prepare_images(release)
    try:
        secrets_to_check = [*credentials.values(), *kafka_secrets]
        command = [*compose, "run", "--build", "--rm", "-T"]
        resources = evidence / "capacity-resources.json"
        monitor = nullcontext()
        additional = []
        release_cases = ()
        junit = evidence / "release-junit.xml"
        junit_args = ("--junitxml=/evidence/release-junit.xml",) if release else ()
        if args.pilot_course:
            additional = [evidence / "course-pilot.json", evidence / "course-pilot-input.json"]
            command.extend((
                "-e", "GRADED_COURSE_PILOT=1", "test", "python", "-m", "pytest", "--tb=short",
                "tests/test_course_pilot.py::test_approved_course_import_and_plan",
            ))
            print("Running the approved local course pilot", flush=True)
        elif args.capacity:
            monitor = sample_resources(project, resources)
            additional = [evidence / "capacity.json", resources]
            command.extend((
                "-e", "GRADED_CAPACITY=1", "test", "python", "-m", "pytest", "--tb=short", *junit_args,
                "tests/test_programming_flow.py::test_bounded_capacity",
            ))
            release_cases = ("test_bounded_capacity",)
            print("Running graded capacity workload", flush=True)
        elif args.broker_recovery or args.db_recovery or args.backlog or args.disk_recovery:
            if args.backlog:
                target, test = "worker", "test_worker_recovers_queued_burst"
                command.extend(("-e", f"GRADED_BACKLOG_SIZE={BACKLOG_BURST}"))
                additional.append(evidence / "worker-lag.json")
            elif args.broker_recovery:
                target, test = "broker", "test_broker_recovery_keeps_accepted_submission"
            elif args.disk_recovery:
                target, test = "disk", "test_disk_recovery_rolls_back_rejected_submission"
            else:
                target, test = "db", "test_db_recovery_preserves_submission_history"
            monitor = restart_recovery(project, evidence, target)
            additional.extend((evidence / f"{target}-recovery.json", evidence / f"{target}-recovery-control.json"))
            command.extend((
                "-e", f"GRADED_{target.upper()}_RECOVERY=1", "test", "python", "-m", "pytest", "--tb=short",
                f"tests/test_programming_flow.py::{test}",
            ))
            print(f"Running graded {target} recovery", flush=True)
        elif release:
            scenarios = release_scenarios()
            release_cases = tuple(scenarios)
            command.extend((
                "-e", "OVM_E2E_ISOLATED_STACK=1", "test", "python", "-m", "pytest", "--tb=short",
                *junit_args, *scenarios.values(),
            ))
            print("Running programming and access checks on published release images", flush=True)
        elif args.kafka_tls:
            release_cases = tuple(f"test_samples_and_graded_on_the_real_judge[{lang}]" for lang in ("python", "go"))
            command.extend((
                "-e", "GRADED_KAFKA_TLS=1", "test", "python", "-m", "pytest", "--tb=short",
                *(f"tests/test_programming_flow.py::{case}" for case in release_cases),
                "tests/test_kafka_activity.py::test_feed_and_content_delivery",
            ))
            print("Checking named Kafka clients", flush=True)
        else:
            command.append("test")
            print("Running graded scenarios", flush=True)
        with monitor:
            result = run_checked_output(command, env=env, secrets=secrets_to_check)
        if result == 0 and any(not path.is_file() for path in additional):
            raise RuntimeError("Graded scenario did not produce its measurements")
        if args.capacity and result == 0 and not json.loads(resources.read_text(encoding="utf-8"))["services"]:
            raise RuntimeError("Capacity scenario did not produce resource measurements")
        if release and junit.is_file():
            additional.append(junit)
        kafka_receipt = None
        if args.kafka_tls and result == 0:
            kafka_receipt = graded_kafka.verify_outcomes(compose, env, evidence)
            kafka_receipt["activity"] = graded_activity.verify_restart(compose, env, kafka_values, evidence)
            kafka_receipt["clients"] = list(graded_activity.CLIENTS)
            additional.extend(evidence / f"kafka-outcomes-{language}.json" for language in ("python", "go"))
            additional.extend(evidence / f"kafka-before-outcomes-{language}.json" for language in ("python", "go"))
            additional.extend(evidence / f"kafka-activity-{phase}.json" for phase in ("before", "after"))
        verify_evidence([evidence / "allure", *(path for path in additional if path.is_file())], secrets_to_check)
        if kafka_receipt is not None:
            (evidence / "kafka-services.json").write_text(json.dumps(kafka_receipt, indent=2), encoding="utf-8")
        if release and result == 0:
            verify_scenarios(junit, release_cases)
            observed = observe_images(project, expected_images)
            receipt = {
                "manifest_sha256": release.manifest_sha,
                "sources": refs,
                "tests_commit": tests_commit,
                "tests_dirty": tests_dirty,
                "scenarios": release_cases,
                "containers": observed,
            }
            if args.production_suites:
                receipt["suite_storage"] = {"profile": "production", "infra_revision": refs["infra"]}
            (evidence / "observed-release.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
        return result
    finally:
        subprocess.run([*compose, "stop"], check=True, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
