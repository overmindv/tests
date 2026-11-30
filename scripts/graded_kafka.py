from __future__ import annotations

import json
import re
import secrets
import subprocess
import time
from pathlib import Path
from uuid import UUID

import yaml

INFRA_REVISION = "e76f7bad3a1eee818fc7b51d792dca8750743854"
OVERLAYS = ("catalog", "tasks", "recommendations")
SOURCE_PATHS = (
    "scripts/kafka/catalog-tls.sh",
    "scripts/kafka/topics.sh",
    *(f"deploy/compose.{name}-kafka-tls.yml" for name in OVERLAYS),
)
CONFIGS = {
    "kafka": {
        "graded-kafka-start": "/opt/overmind/kafka/catalog-tls.sh",
        "graded-kafka-broker": "/run/kafka/broker.pem",
    },
    "kafka-topics": {
        "graded-kafka-start": "/opt/overmind/kafka/catalog-tls.sh",
        "graded-kafka-topics": "/opt/overmind/kafka/topics.sh",
        "graded-kafka-ca": "/run/kafka/ca.pem",
    },
    **{name: {"graded-kafka-ca": "/run/kafka/ca.pem"} for name in ("entities", "tasks", "recommendations")},
}
_CREDENTIALS = {
    "BROKER": (),
    "ADMIN": (("kafka-topics", "OVM_KAFKA_CATALOG_ADMIN_PASSWORD"),),
    "ENTITIES": (("entities", "KAFKA_SASL_PASSWORD"),),
    "TASKS": (("tasks", "KAFKA_SASL_PASSWORD"),),
    "RECOMMENDATIONS": (("recommendations", "KAFKA_SASL_PASSWORD"),),
}
_PRIVATE_KEY_MARKERS = ("-----BEGIN PRIVATE KEY-----", "-----BEGIN EC PRIVATE KEY-----")


def credential_key(role: str) -> str:
    return f"OVM_KAFKA_{'CATALOG_' if role in {'BROKER', 'ADMIN', 'ENTITIES'} else ''}{role}_PASSWORD"


def config_files(values: dict) -> dict[str, str]:
    return {
        f"graded-kafka-{name}": values[f"GRADED_KAFKA_{name.upper()}"] for name in ("ca", "broker", "start", "topics")
    }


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
    values = {credential_key(role): secrets.token_hex(32) for role in _CREDENTIALS}
    values.update(
        {
            "GRADED_KAFKA_CA": str((directory / "ca.pem").resolve()),
            "GRADED_KAFKA_BROKER": str(bundle.resolve()),
            "GRADED_KAFKA_START": str((infra / SOURCE_PATHS[0]).resolve()),
            "GRADED_KAFKA_TOPICS": str((infra / SOURCE_PATHS[1]).resolve()),
        }
    )
    services = {}
    for name in OVERLAYS:
        data = yaml.safe_load((infra / f"deploy/compose.{name}-kafka-tls.yml").read_text(encoding="utf-8"))
        for service, spec in data["services"].items():
            spec = {key: value for key, value in spec.items() if key != "volumes"}
            current = services.setdefault(service, {})
            for key, value in spec.items():
                if key in {"environment", "depends_on"}:
                    current.setdefault(key, {}).update(value)
                else:
                    current[key] = value
    for name, targets in CONFIGS.items():
        services[name]["configs"] = [{"source": source, "target": target} for source, target in targets.items()]
    services["kafka-topics"]["environment"].update({"KAFKA_TOPIC_PARTITIONS": "1"})
    services["tasks"]["environment"]["TASKS_LEARNING_OUTCOMES_ENABLED"] = "true"
    services["recommendations"]["environment"]["RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED"] = "true"
    for name in ("tasks", "recommendations"):
        services[name]["environment"]["ENV"] = "production"
    configs = {name: {"file": path} for name, path in config_files(values).items()}
    return (
        {"services": services, "configs": configs},
        values,
        [values[credential_key(role)] for role in _CREDENTIALS] + private + list(_PRIVATE_KEY_MARKERS),
    )


def validate(model: dict, values: dict) -> None:
    services = model["services"]
    provisioning = services["kafka-topics"]
    if provisioning.get("read_only") is not True or any(
        provisioning["environment"].get(f"OVM_KAFKA_{role}_TLS") != "true" for role in ("TASKS", "RECOMMENDATIONS")
    ):
        raise RuntimeError("Kafka fixture provisioning must stay read-only and use named client ACLs")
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
    for name in ("entities", "tasks", "recommendations"):
        expected = {
            "KAFKA_BOOTSTRAP_SERVERS": "kafka:9094",
            "KAFKA_TLS_ENABLED": "true",
            "KAFKA_TLS_SERVER_NAME": "kafka",
            "KAFKA_SASL_MECHANISM": "PLAIN",
            "KAFKA_SASL_USERNAME": name,
            "KAFKA_TLS_CA_FILE": "/run/kafka/ca.pem",
        }
        if name in {"tasks", "recommendations"}:
            expected["ENV"] = "production"
        if any(services[name]["environment"].get(key) != value for key, value in expected.items()):
            raise RuntimeError("Fixture Kafka client does not use verified TLS")
    for name, targets in CONFIGS.items():
        actual = {item["source"]: item["target"] for item in services[name].get("configs", [])}
        if actual != targets:
            raise RuntimeError("Fixture Kafka config targets changed")
    for name, path in config_files(values).items():
        if Path(model["configs"][name]["file"]).resolve() != Path(path).resolve():
            raise RuntimeError("Fixture Kafka config file changed")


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
            return {
                "infra_revision": INFRA_REVISION,
                "transport": "SASL_SSL",
                "languages": ["python", "go"],
                "graded_outcomes": len(expected),
                "recommendations_outcomes": len(observed),
            }
        if time.monotonic() >= deadline:
            raise RuntimeError("Recommendations did not persist the expected Kafka outcomes")
        time.sleep(1)
