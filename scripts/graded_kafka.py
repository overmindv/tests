from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from uuid import UUID

import yaml

INFRA_REVISION = "20b559496fa8859e0b988359ccb56c28426d81e3"
SOURCE_REVISIONS = {
    "content": "4f6959b2c5d91ebe0ff894e7f133d13b5e660c06",
    "feed": "eb93e392b5bb89e93fb048b0f039bc62cdbcfdef",
}
OVERLAYS = ("catalog", "tasks", "recommendations", "sandbox", "content", "feed")
FILES = ("ca", "broker", "start", "topics", "worker-user", "worker-password")
SOURCE_PATHS = (
    "scripts/kafka/catalog-tls.sh",
    "scripts/kafka/topics.sh",
    *(f"deploy/compose.{name}-kafka-tls.yml" for name in OVERLAYS),
    "deploy/compose.kafka-final.yml",
)
CONFIGS = {
    "kafka": {
        "graded-kafka-start": "/opt/overmind/kafka/catalog-tls.sh",
        "graded-kafka-broker": "/run/kafka/broker.pem",
        "graded-kafka-ca": "/run/kafka/ca.pem",
    },
    "kafka-topics": {
        "graded-kafka-start": "/opt/overmind/kafka/catalog-tls.sh",
        "graded-kafka-topics": "/opt/overmind/kafka/topics.sh",
        "graded-kafka-ca": "/run/kafka/ca.pem",
        "graded-kafka-worker-password": "/run/kafka/worker/password",
    },
    "sandbox": {
        "graded-kafka-ca": "/run/kafka/ca.pem",
        "graded-kafka-worker-user": "/run/kafka/worker/username",
        "graded-kafka-worker-password": "/run/kafka/worker/password",
    },
    **{name: {"graded-kafka-ca": "/run/kafka/ca.pem"} for name in ("entities", "tasks", "recommendations", "content", "feed")},
}
_CREDENTIALS = {
    "BROKER": (),
    "ADMIN": (("kafka-topics", "OVM_KAFKA_CATALOG_ADMIN_PASSWORD"),),
    "ENTITIES": (("entities", "KAFKA_SASL_PASSWORD"),),
    "TASKS": (("tasks", "KAFKA_SASL_PASSWORD"),),
    "RECOMMENDATIONS": (("recommendations", "KAFKA_SASL_PASSWORD"),),
    "CONTENT": (("content", "KAFKA_SASL_PASSWORD"),),
    "FEED": (("feed", "KAFKA_SASL_PASSWORD"),),
}
_PRIVATE_KEY_MARKERS = ("-----BEGIN PRIVATE KEY-----", "-----BEGIN EC PRIVATE KEY-----")
FINAL_LISTENER_PROBE = """import socket
with socket.create_connection(('kafka', 9094), timeout=3):
    pass
try:
    socket.create_connection(('kafka', 9092), timeout=3).close()
except ConnectionRefusedError:
    pass
else:
    raise SystemExit('Plaintext Kafka listener remains open')
"""


def credential_key(role: str) -> str:
    return f"OVM_KAFKA_{'CATALOG_' if role in {'BROKER', 'ADMIN', 'ENTITIES'} else ''}{role}_PASSWORD"


def config_files(values: dict) -> dict[str, str]:
    return {f"graded-kafka-{name}": values[f"GRADED_KAFKA_{name.upper().replace('-', '_')}"] for name in FILES}


def prepare(infra: Path, directory: Path) -> tuple[dict, dict, list[str]]:
    directory.mkdir()
    commands = (
        (
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=graded-kafka-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            "ca.key",
            "-out",
            "ca.pem",
        ),
        (
            "req",
            "-new",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            "/CN=kafka",
            "-keyout",
            "broker.key",
            "-out",
            "broker.csr",
        ),
        (
            "x509",
            "-req",
            "-in",
            "broker.csr",
            "-CA",
            "ca.pem",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-days",
            "1",
            "-extfile",
            "extensions.cnf",
            "-out",
            "broker.pem",
        ),
    )
    (directory / "extensions.cnf").write_text(
        "subjectAltName=DNS:kafka\nextendedKeyUsage=serverAuth\n",
        encoding="ascii",
    )
    for args in commands:
        subprocess.run(
            ["openssl", *args], cwd=directory, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    private = [(directory / name).read_text(encoding="ascii") for name in ("ca.key", "broker.key")]
    bundle = directory / "broker-bundle.pem"
    bundle.write_text(private[1] + (directory / "broker.pem").read_text(encoding="ascii"), encoding="ascii")
    password = secrets.token_hex(32)
    (directory / "worker-username").write_text("sandbox", encoding="ascii")
    (directory / "worker-password").write_text(password, encoding="ascii")
    values = {credential_key(role): secrets.token_hex(32) for role in _CREDENTIALS}
    values.update(
        {
            "GRADED_KAFKA_CA": str((directory / "ca.pem").resolve()),
            "GRADED_KAFKA_BROKER": str(bundle.resolve()),
            "GRADED_KAFKA_START": str((infra / SOURCE_PATHS[0]).resolve()),
            "GRADED_KAFKA_TOPICS": str((infra / SOURCE_PATHS[1]).resolve()),
            "GRADED_KAFKA_WORKER_USER": str((directory / "worker-username").resolve()),
            "GRADED_KAFKA_WORKER_PASSWORD": str((directory / "worker-password").resolve()),
        }
    )
    services = {}
    for path in SOURCE_PATHS[2:]:
        data = yaml.safe_load((infra / path).read_text(encoding="utf-8"))
        for service, spec in data["services"].items():
            spec = {key: value for key, value in spec.items() if key != "volumes"}
            current = services.setdefault(service, {})
            for key, value in spec.items():
                if key in {"environment", "depends_on"}:
                    current.setdefault(key, {}).update(value)
                else:
                    current[key] = value
    feed_image = "${GRADED_FEED_IMAGE:?pinned Feed image required}"
    feed_database = "postgres://feed:${GRADED_FEED_PASSWORD}@feed-db:5432/feed?sslmode=disable"
    base = yaml.safe_load((Path(__file__).resolve().parents[1] / "ci/graded.compose.yml").read_text(encoding="utf-8"))
    services["feed-db"] = {
        **base["x-postgres"],
        "environment": {"POSTGRES_USER": "feed", "POSTGRES_DB": "feed", "POSTGRES_PASSWORD": "${GRADED_FEED_PASSWORD}"},
    }
    services["feed-migrate"] = {
        "image": feed_image,
        "pull_policy": "never",
        "environment": {"DATABASE_URL": feed_database},
        "command": ["migrate", "--dir", "/app/migrations", "up"],
        "depends_on": {"feed-db": {"condition": "service_healthy"}},
    }
    services["feed"].update(
        {
            "image": feed_image,
            "pull_policy": "never",
            "depends_on": {
                "feed-migrate": {"condition": "service_completed_successfully"},
                "kafka-topics": {"condition": "service_completed_successfully"},
            },
            "healthcheck": {
                "test": ["CMD", "wget", "-qO-", "http://127.0.0.1:8080/ready"],
                "interval": "2s",
                "timeout": "3s",
                "retries": 30,
            },
        }
    )
    services["feed"]["environment"].update(
        {
            "DATABASE_URL": feed_database,
            "HTTP_ADDR": ":8080",
            "ENV": "production",
            "FEED_GATEWAY_TOKEN": "${GRADED_FEED_TOKEN}",
            "KAFKA_CONTENT_MATERIAL_TOPIC": "content.material.v1",
            "FEED_MATERIAL_CARDS_ENABLED": "true",
        }
    )
    services["content"]["environment"].update(
        {
            "KAFKA_ENABLED": "true",
            "KAFKA_OUTBOX_POLL_INTERVAL": "100ms",
            "CONTENT_ACTIVITY_ENABLED": "true",
            "ENV": "production",
        }
    )
    services["api-gateway"] = {
        "environment": {"FEED_URL": "http://feed:8080"},
        "depends_on": {"feed": {"condition": "service_healthy"}},
    }
    for name, targets in CONFIGS.items():
        services[name]["configs"] = [{"source": source, "target": target} for source, target in targets.items()]
    services["kafka-topics"]["environment"].update(
        {
            "KAFKA_TOPIC_PARTITIONS": "1",
            "OVM_KAFKA_FEED_TLS": "true",
            "OVM_KAFKA_CONTENT_TLS": "true",
        }
    )
    services["tasks"]["environment"]["TASKS_LEARNING_OUTCOMES_ENABLED"] = "true"
    services["recommendations"]["environment"]["RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED"] = "true"
    for name in ("tasks", "recommendations"):
        services[name]["environment"]["ENV"] = "production"
    configs = {name: {"file": path} for name, path in config_files(values).items()}
    return (
        {"services": services, "configs": configs},
        values,
        [values[credential_key(role)] for role in _CREDENTIALS] + [password] + private + list(_PRIVATE_KEY_MARKERS),
    )


def validate(model: dict, values: dict) -> None:
    services = model["services"]
    provisioning = services["kafka-topics"]
    if provisioning.get("read_only") is not True or any(
        provisioning["environment"].get(f"OVM_KAFKA_{role}_TLS") != "true"
        for role in ("FEED", "CONTENT", "SANDBOX", "TASKS", "RECOMMENDATIONS")
    ):
        raise RuntimeError("Kafka fixture provisioning must stay read-only and use named client ACLs")
    broker = services["kafka"]["environment"]
    if provisioning["environment"].get("OVM_KAFKA_FINALIZED") != "true" or (
        broker.get("KAFKA_LISTENERS") != "CONTROLLER://127.0.0.1:9093,REPLICA://127.0.0.1:9095,SECURE://:9094"
        or broker.get("KAFKA_ADVERTISED_LISTENERS") != "REPLICA://127.0.0.1:9095,SECURE://kafka:9094"
        or broker.get("KAFKA_LISTENER_SECURITY_PROTOCOL_MAP")
        != "CONTROLLER:SASL_PLAINTEXT,REPLICA:SASL_PLAINTEXT,SECURE:SASL_SSL"
    ):
        raise RuntimeError("Kafka fixture requires the final TLS-only listener profile")
    if services.get("feed", {}).get("environment", {}).get("KAFKA_CONTENT_MATERIAL_TOPIC") != "content.material.v1" or (
        services["content"]["environment"].get("KAFKA_ENABLED") != "true"
        or services["content"]["environment"].get("CONTENT_ACTIVITY_ENABLED") != "true"
    ):
        raise RuntimeError("All six Kafka clients and Content activity must be enabled")
    if services["tasks"]["environment"].get("TASKS_LEARNING_OUTCOMES_ENABLED") != "true" or (
        services["recommendations"]["environment"].get("RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED") != "true"
    ):
        raise RuntimeError("Kafka fixture requires both learning outcome feature flags")
    for role, peers in _CREDENTIALS.items():
        key = credential_key(role)
        value = values[key]
        if not re.fullmatch(r"[a-f0-9]{64}", value):
            raise RuntimeError("Invalid fixture Kafka credential")
        found = {
            (name, field)
            for name, spec in services.items()
            for field, content in spec.get("environment", {}).items()
            if isinstance(content, str) and value in content
        }
        if found != {("kafka", key), *peers}:
            raise RuntimeError("Fixture Kafka credential reached an unexpected service")
    for name in ("entities", "tasks", "recommendations", "content", "feed"):
        expected = {
            "KAFKA_BOOTSTRAP_SERVERS": "kafka:9094",
            "KAFKA_TLS_ENABLED": "true",
            "KAFKA_TLS_SERVER_NAME": "kafka",
            "KAFKA_SASL_MECHANISM": "PLAIN",
            "KAFKA_SASL_USERNAME": name,
            "KAFKA_TLS_CA_FILE": "/run/kafka/ca.pem",
        }
        if name in {"tasks", "recommendations", "content", "feed"}:
            expected["ENV"] = "production"
        if any(services[name]["environment"].get(key) != value for key, value in expected.items()):
            raise RuntimeError("Fixture Kafka client does not use verified TLS")
    worker = services["sandbox"]["environment"]
    expected = {
        "SANDBOX_KAFKA_BROKERS": "kafka:9094",
        "SANDBOX_KAFKA_SECURITY_PROTOCOL": "SASL_SSL",
        "SANDBOX_KAFKA_TLS_CA_FILE": "/run/kafka/ca.pem",
        "SANDBOX_KAFKA_SASL_MECHANISM": "SCRAM-SHA-256",
        "SANDBOX_KAFKA_SASL_USERNAME_FILE": "/run/kafka/worker/username",
        "SANDBOX_KAFKA_SASL_PASSWORD_FILE": "/run/kafka/worker/password",
    }
    if any(worker.get(key) != value for key, value in expected.items()):
        raise RuntimeError("Sandbox Kafka client does not use verified SCRAM TLS")
    if Path(values["GRADED_KAFKA_WORKER_USER"]).read_text(encoding="ascii") != "sandbox":
        raise RuntimeError("Unexpected Sandbox Kafka identity")
    password = Path(values["GRADED_KAFKA_WORKER_PASSWORD"]).read_text(encoding="ascii")
    if not re.fullmatch(r"[a-f0-9]{64}", password) or any(
        password in str(value) for spec in services.values() for value in spec.get("environment", {}).values()
    ):
        raise RuntimeError("Sandbox Kafka password must only be supplied as a file")
    for name, targets in CONFIGS.items():
        actual = {
            item["source"]: item["target"]
            for item in services[name].get("configs", [])
            if item["source"].startswith("graded-kafka-")
        }
        if actual != targets:
            raise RuntimeError("Fixture Kafka config targets changed")
    for name, path in config_files(values).items():
        if Path(model["configs"][name]["file"]).resolve() != Path(path).resolve():
            raise RuntimeError("Fixture Kafka config file changed")


def verify_listener(compose: list[str], env: dict) -> None:
    result = subprocess.run(
        [*compose, "run", "--rm", "--no-deps", "-T", "--entrypoint", "python", "test", "-c", FINAL_LISTENER_PROBE],
        env=env,
        capture_output=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("Kafka final listener network probe failed")


def verify_outcomes(compose: list[str], env: dict, evidence: Path) -> dict:
    expected = {}
    for language in ("python", "go"):
        path = evidence / f"kafka-outcomes-{language}.json"
        if not path.is_file() or path.stat().st_size > 8192:
            raise RuntimeError("Missing Kafka service scenario evidence")
        entries = json.loads(path.read_text(encoding="utf-8"))
        if len(entries) != 4 or {item["verdict"] for item in entries} != {
            "accepted",
            "wrong_answer",
            "output_limit_exceeded",
            "time_limit_exceeded",
        }:
            raise RuntimeError("Incomplete Kafka service scenario evidence")
        for item in entries:
            submission = str(UUID(item["submission_id"]))
            if submission in expected:
                raise RuntimeError("Duplicate Kafka service scenario submission")
            expected[submission] = item["verdict"]
    identifiers = ",".join(f"'{value}'" for value in expected)
    query = (
        "SELECT coalesce(json_object_agg(submission_id, verdict), '{}'::json) FROM learning_task_outcomes "
        f"WHERE submission_id IN ({identifiers})"
    )
    deadline = time.monotonic() + 40
    while True:
        result = subprocess.run(
            [
                *compose,
                "exec",
                "-T",
                "recommendations-db",
                "psql",
                "-U",
                "recommendations",
                "-d",
                "recommendations",
                "-tA",
                "-c",
                query,
            ],
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        observed = json.loads(result.stdout)
        if observed == expected:
            verify_listener(compose, env)
            return {
                "infra_revision": INFRA_REVISION,
                "transport": "SASL_SSL",
                "languages": ["python", "go"],
                "graded_outcomes": len(expected),
                "recommendations_outcomes": len(observed),
                "legacy_listener": "closed",
                "clients": ["entities", "tasks", "recommendations", "sandbox"],
            }
        if time.monotonic() >= deadline:
            raise RuntimeError("Recommendations did not persist the expected Kafka outcomes")
        time.sleep(1)
