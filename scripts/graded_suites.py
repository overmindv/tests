from __future__ import annotations

from pathlib import Path

_FILES = {
    "init": ("deploy/minio/init.sh", "/app/minio/init.sh"),
    "media": ("deploy/minio/media.json", "/app/minio/media.json"),
    "reader": ("deploy/minio/tests-reader.json", "/app/minio/tests-reader.json"),
    "writer": ("deploy/minio/tests-writer.json", "/app/minio/tests-writer.json"),
    "artifacts": ("deploy/minio/artifacts-writer.json", "/app/minio/artifacts-writer.json"),
    "public": ("config/media/public-policy.json", "/etc/media/public-policy.json"),
}
SOURCE_PATHS = tuple(path for path, _ in _FILES.values())
_MOUNTS = {f"graded-minio-{name}": target for name, (_, target) in _FILES.items()}
CONFIGS = {name: _MOUNTS for name in ("media-buckets", "suite-bucket")}
_IDENTITIES = (
    ("media", "MEDIA_S3_ACCESS_KEY", "MEDIA_S3_SECRET_KEY", "GRADED_MEDIA_S3_SECRET", "ovm-media-00000001"),
    ("sandbox", "SANDBOX_TESTS_ACCESS_KEY_ID", "SANDBOX_TESTS_SECRET_ACCESS_KEY", "GRADED_S3_READER", "ovm-tests-00000001"),
    ("tasks", "TASKS_SUITE_S3_ACCESS_KEY_ID", "TASKS_SUITE_S3_SECRET_ACCESS_KEY", "GRADED_S3_WRITER", "ovm-suites-00000001"),
    (None, "SANDBOX_ARTIFACTS_ACCESS_KEY_ID", "SANDBOX_ARTIFACTS_SECRET_ACCESS_KEY", "GRADED_S3_ARTIFACTS", "ovm-art-00000001"),
    ("minio", "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD", "GRADED_S3_ROOT", "fixture-root"),
)
_SUITE_ENV = {
    "tasks": {
        "TASKS_SUITE_S3_ENDPOINT": "http://minio:9000",
        "TASKS_SUITE_S3_REGION": "us-east-1",
        "TASKS_SUITE_S3_BUCKET": "sandbox-tests",
        "TASKS_SUITE_S3_PREFIX": "sandbox-tests/prod",
    },
    "sandbox": {
        "SANDBOX_TESTS_ENDPOINT": "http://minio:9000",
        "SANDBOX_TESTS_REGION": "us-east-1",
        "SANDBOX_TESTS_BUCKET": "sandbox-tests",
        "SANDBOX_TESTS_KEY_PREFIX": "sandbox-tests/prod",
    },
}


def config_files(infra: Path) -> dict[str, str]:
    return {f"graded-minio-{name}": str((infra / path).resolve()) for name, (path, _) in _FILES.items()}


def prepare(infra: Path, credentials: dict[str, str]) -> dict:
    if any(not (infra / path).is_file() or (infra / path).is_symlink() for path in SOURCE_PATHS):
        raise RuntimeError("Production suites require Infra with the suite writer policy")
    configs = {name: {"file": path} for name, path in config_files(infra).items()}
    services = {name: {"environment": values.copy()} for name, values in _SUITE_ENV.items()}
    provisioning = {}
    values = [credentials[key] for _, _, _, key, _ in _IDENTITIES]
    if len(set(values)) != len(values) or any(len(value) != 40 for value in values):
        raise RuntimeError("Production suites require separate 40-character fixture secrets")
    for owner, access, secret, key, identity in _IDENTITIES:
        pair = {access: identity, secret: credentials[key]}
        provisioning.update(pair)
        if owner is not None:
            services.setdefault(owner, {}).setdefault("environment", {}).update(pair)
    for name in CONFIGS:
        services[name] = {
            "entrypoint": ["/bin/sh", "/app/minio/init.sh"],
            "command": [],
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "tmpfs": ["/tmp:size=16777216,mode=0700,uid=65532,gid=65532"],
            "environment": provisioning.copy(),
            "configs": [{"source": source, "target": target} for source, target in _MOUNTS.items()],
        }
    services["suite-bucket"]["depends_on"] = {"media-buckets": {"condition": "service_completed_successfully"}}
    return {"services": services, "configs": configs}


def validate(model: dict, infra: Path, credentials: dict[str, str]) -> None:
    expected = prepare(infra, credentials)
    services = model["services"]
    for name, config in expected["configs"].items():
        actual = model.get("configs", {}).get(name, {})
        if set(actual) - {"name", "file"} or Path(actual.get("file", "")).resolve() != Path(config["file"]):
            raise RuntimeError("Production MinIO config differs from the pinned Infra source")
    for name, spec in expected["services"].items():
        actual = services[name]
        environment = actual.get("environment") or {}
        if any(environment.get(key) != value for key, value in spec["environment"].items()):
            raise RuntimeError(f"Production MinIO environment changed in {name}")
        if name in CONFIGS:
            if any(actual.get(key) != spec[key] for key in ("entrypoint", "command", "read_only")):
                raise RuntimeError("Production MinIO must run the pinned bootstrap read-only")
            mounts = actual.get("configs") or []
            if len(mounts) != len(_MOUNTS) or {item["source"]: item["target"] for item in mounts} != _MOUNTS:
                raise RuntimeError("Production MinIO bootstrap requires all pinned configs")
    if services["suite-bucket"].get("depends_on", {}).get("media-buckets", {}).get("condition") != (
        "service_completed_successfully"
    ):
        raise RuntimeError("Production MinIO bootstrap must be repeated sequentially")
    for owner, access, secret, key, identity in _IDENTITIES:
        allowed = {*CONFIGS, owner} - {None}
        for name, spec in services.items():
            for variable, value in (spec.get("environment") or {}).items():
                if name not in allowed and (
                    variable in {access, secret} or credentials[key] in str(value) or value == identity
                ):
                    raise RuntimeError(f"Unexpected MinIO credential in {name}")
