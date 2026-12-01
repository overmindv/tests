from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from scripts import graded_kafka as kafka
from scripts.check_evidence import verify_console
from scripts.run_graded_e2e import validate_stack


@pytest.fixture
def fixture(tmp_path):
    values = {kafka.credential_key(role): f"{i:064x}" for i, role in enumerate(kafka._CREDENTIALS, 101)}
    values.update({f"GRADED_KAFKA_{name.upper().replace('-', '_')}": str(tmp_path / name) for name in kafka.FILES})
    (tmp_path / "worker-user").write_text("sandbox", encoding="ascii")
    (tmp_path / "worker-password").write_text("b" * 64, encoding="ascii")
    services = {
        name: {
            "environment": {},
            "configs": [{"source": source, "target": target} for source, target in targets.items()],
        }
        for name, targets in kafka.CONFIGS.items()
    }
    for role, peers in kafka._CREDENTIALS.items():
        key = kafka.credential_key(role)
        services["kafka"]["environment"][key] = values[key]
        for name, field in peers:
            services[name]["environment"][field] = values[key]
    services["kafka-topics"]["read_only"] = True
    services["kafka-topics"]["environment"].update(
        {
            "OVM_KAFKA_FEED_TLS": "true",
            "OVM_KAFKA_CONTENT_TLS": "true",
            "OVM_KAFKA_SANDBOX_TLS": "true",
            "OVM_KAFKA_TASKS_TLS": "true",
            "OVM_KAFKA_RECOMMENDATIONS_TLS": "true",
            "OVM_KAFKA_FINALIZED": "true",
        }
    )
    services["kafka"]["environment"].update(
        {
            "KAFKA_LISTENERS": "CONTROLLER://127.0.0.1:9093,REPLICA://127.0.0.1:9095,SECURE://:9094",
            "KAFKA_ADVERTISED_LISTENERS": "REPLICA://127.0.0.1:9095,SECURE://kafka:9094",
            "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP": "CONTROLLER:SASL_PLAINTEXT,REPLICA:SASL_PLAINTEXT,SECURE:SASL_SSL",
        }
    )
    services["content"]["environment"].update({"KAFKA_ENABLED": "true", "CONTENT_ACTIVITY_ENABLED": "true"})
    services["feed"]["environment"]["KAFKA_CONTENT_MATERIAL_TOPIC"] = "content.material.v1"
    services["sandbox"]["environment"].update(
        {
            "SANDBOX_KAFKA_BROKERS": "kafka:9094",
            "SANDBOX_KAFKA_SECURITY_PROTOCOL": "SASL_SSL",
            "SANDBOX_KAFKA_TLS_CA_FILE": "/run/kafka/ca.pem",
            "SANDBOX_KAFKA_SASL_MECHANISM": "SCRAM-SHA-256",
            "SANDBOX_KAFKA_SASL_USERNAME_FILE": "/run/kafka/worker/username",
            "SANDBOX_KAFKA_SASL_PASSWORD_FILE": "/run/kafka/worker/password",
        }
    )
    services["tasks"]["environment"]["TASKS_LEARNING_OUTCOMES_ENABLED"] = "true"
    services["recommendations"]["environment"]["RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED"] = "true"
    for name in ("tasks", "recommendations", "content", "feed"):
        services[name]["environment"]["ENV"] = "production"
    for name in ("entities", "tasks", "recommendations", "content", "feed"):
        services[name]["environment"].update(
            {
                "KAFKA_BOOTSTRAP_SERVERS": "kafka:9094",
                "KAFKA_TLS_ENABLED": "true",
                "KAFKA_TLS_SERVER_NAME": "kafka",
                "KAFKA_SASL_MECHANISM": "PLAIN",
                "KAFKA_SASL_USERNAME": name,
                "KAFKA_TLS_CA_FILE": "/run/kafka/ca.pem",
            }
        )
    model = {
        "services": services,
        "networks": {name: {"internal": True} for name in ("default", "judge")},
        "configs": {name: {"file": path} for name, path in kafka.config_files(values).items()},
    }
    return model, values


def test_kafka_configs_are_only_available_in_the_tls_fixture(fixture, tmp_path):
    model, values = fixture
    kafka.validate(model, values)
    validate_stack(model, tmp_path, kafka_files=kafka.config_files(values))
    with pytest.raises(RuntimeError, match="config must be inline"):
        validate_stack(model, tmp_path)


@pytest.mark.parametrize("name", ["tasks", "recommendations", "entities", "content", "feed"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("KAFKA_BOOTSTRAP_SERVERS", "kafka:9092"),
        ("KAFKA_TLS_ENABLED", "false"),
        ("KAFKA_TLS_SERVER_NAME", "foreign"),
        ("KAFKA_SASL_USERNAME", "catalog_admin"),
    ],
)
def test_clients_cannot_silently_return_to_plaintext_or_another_identity(fixture, name, field, value):
    model, values = fixture
    model["services"][name]["environment"][field] = value
    with pytest.raises(RuntimeError, match="verified TLS"):
        kafka.validate(model, values)


def test_runtime_cannot_receive_a_kafka_password_or_private_key(fixture, tmp_path):
    model, values = fixture
    model["services"]["sandbox"] = {"environment": {"UNEXPECTED": values[kafka.credential_key("TASKS")]}}
    with pytest.raises(RuntimeError, match="unexpected service"):
        kafka.validate(model, values)
    model["services"].pop("sandbox")
    model["services"]["gojudge"] = {
        "privileged": True,
        "read_only": True,
        "networks": {"judge": {}},
        "configs": [{"source": "graded-kafka-broker", "target": "/run/kafka/broker.pem"}],
    }
    with pytest.raises(RuntimeError, match="Unexpected config"):
        validate_stack(model, tmp_path, kafka_files=kafka.config_files(values))


def test_wrong_ca_and_config_target_are_rejected(fixture):
    model, values = fixture
    model["configs"]["graded-kafka-ca"]["file"] = "/foreign/ca"
    with pytest.raises(RuntimeError, match="config file"):
        kafka.validate(model, values)
    model["configs"]["graded-kafka-ca"]["file"] = values["GRADED_KAFKA_CA"]
    model["services"]["tasks"]["configs"][0]["target"] = "/wrong-path"
    with pytest.raises(RuntimeError, match="config targets"):
        kafka.validate(model, values)


def test_kafka_file_allowlist_cannot_be_replaced_by_inline_scripts(fixture, tmp_path):
    model, values = fixture
    model["configs"]["graded-kafka-start"] = {"content": "unexpected"}
    with pytest.raises(RuntimeError, match="Unexpected Kafka fixture config file"):
        validate_stack(model, tmp_path, kafka_files=kafka.config_files(values))


@pytest.mark.parametrize(
    "change",
    [
        "read_only",
        "OVM_KAFKA_FEED_TLS",
        "OVM_KAFKA_CONTENT_TLS",
        "OVM_KAFKA_SANDBOX_TLS",
        "OVM_KAFKA_TASKS_TLS",
        "OVM_KAFKA_RECOMMENDATIONS_TLS",
    ],
)
def test_provisioning_cannot_weaken_the_filesystem_or_named_acls(fixture, change):
    model, values = fixture
    service = model["services"]["kafka-topics"]
    if change == "read_only":
        service[change] = False
    else:
        service["environment"][change] = "false"
    with pytest.raises(RuntimeError, match="read-only"):
        kafka.validate(model, values)


@pytest.mark.parametrize(
    "field,value",
    [
        ("KAFKA_LISTENERS", "SECURE://:9094,INTERNAL://:9092"),
        ("KAFKA_ADVERTISED_LISTENERS", "SECURE://kafka:9094,INTERNAL://kafka:9092"),
        ("KAFKA_LISTENER_SECURITY_PROTOCOL_MAP", "INTERNAL:PLAINTEXT,SECURE:SASL_SSL"),
    ],
)
def test_final_fixture_cannot_reopen_the_legacy_listener(fixture, field, value):
    model, values = fixture
    model["services"]["kafka"]["environment"][field] = value
    with pytest.raises(RuntimeError, match="TLS-only"):
        kafka.validate(model, values)


def test_final_acl_cleanup_cannot_be_disabled(fixture):
    model, values = fixture
    model["services"]["kafka-topics"]["environment"]["OVM_KAFKA_FINALIZED"] = "false"
    with pytest.raises(RuntimeError, match="TLS-only"):
        kafka.validate(model, values)


@pytest.mark.parametrize(
    "field,value",
    [
        ("SANDBOX_KAFKA_BROKERS", "kafka:9092"),
        ("SANDBOX_KAFKA_SECURITY_PROTOCOL", "PLAINTEXT"),
        ("SANDBOX_KAFKA_TLS_CA_FILE", ""),
        ("SANDBOX_KAFKA_SASL_MECHANISM", "PLAIN"),
        ("SANDBOX_KAFKA_SASL_USERNAME_FILE", "/foreign/username"),
        ("SANDBOX_KAFKA_SASL_PASSWORD_FILE", "/foreign/password"),
    ],
)
def test_worker_cannot_disable_scram_or_replace_credential_files(fixture, field, value):
    model, values = fixture
    model["services"]["sandbox"]["environment"][field] = value
    with pytest.raises(RuntimeError, match="SCRAM TLS"):
        kafka.validate(model, values)


def test_worker_cannot_use_an_admin_identity(fixture):
    model, values = fixture
    Path(values["GRADED_KAFKA_WORKER_USER"]).write_text("catalog_admin", encoding="ascii")
    with pytest.raises(RuntimeError, match="identity"):
        kafka.validate(model, values)


def test_worker_password_cannot_enter_any_service_environment(fixture):
    model, values = fixture
    password = Path(values["GRADED_KAFKA_WORKER_PASSWORD"]).read_text(encoding="ascii")
    model["services"]["sandbox"]["environment"]["UNEXPECTED"] = password
    with pytest.raises(RuntimeError, match="only be supplied as a file"):
        kafka.validate(model, values)


@pytest.mark.parametrize("service,field", [("content", "KAFKA_ENABLED"), ("feed", "KAFKA_CONTENT_MATERIAL_TOPIC")])
def test_final_receipt_requires_both_activity_clients(fixture, service, field):
    model, values = fixture
    model["services"][service]["environment"][field] = "false"
    with pytest.raises(RuntimeError, match="All six"):
        kafka.validate(model, values)


def test_worker_secret_file_cannot_be_mounted_into_the_executor(fixture, tmp_path):
    model, values = fixture
    model["services"]["gojudge"] = {
        "privileged": True,
        "read_only": True,
        "networks": {"judge": {}},
        "configs": [{"source": "graded-kafka-worker-password", "target": "/run/kafka/worker/password"}],
    }
    with pytest.raises(RuntimeError, match="Unexpected config"):
        validate_stack(model, tmp_path, kafka_files=kafka.config_files(values))


@pytest.mark.parametrize(
    "name,flag",
    [
        ("tasks", "TASKS_LEARNING_OUTCOMES_ENABLED"),
        ("recommendations", "RECOMMENDATIONS_LEARNING_EVIDENCE_ENABLED"),
    ],
)
def test_learning_event_pipeline_cannot_be_disabled_in_the_probe(fixture, name, flag):
    model, values = fixture
    model["services"][name]["environment"][flag] = "false"
    with pytest.raises(RuntimeError, match="feature flags"):
        kafka.validate(model, values)


def test_certificate_key_headers_cannot_enter_test_output():
    for marker in kafka._PRIVATE_KEY_MARKERS:
        with pytest.raises(RuntimeError, match="privacy check"):
            verify_console((marker + "\r\nfixture-key\r\n").encode(), list(kafka._PRIVATE_KEY_MARKERS))


def outcomes(tmp_path):
    expected = {}
    for i, language in enumerate(("python", "go")):
        entries = [
            {"submission_id": str(UUID(int=10 * i + n)), "verdict": verdict}
            for n, verdict in enumerate(
                ("accepted", "wrong_answer", "output_limit_exceeded", "time_limit_exceeded"),
                1,
            )
        ]
        (tmp_path / f"kafka-outcomes-{language}.json").write_text(json.dumps(entries), encoding="utf-8")
        expected.update({row["submission_id"]: row["verdict"] for row in entries})
    return expected


def test_service_evidence_requires_the_actual_recommendations_projection(tmp_path, monkeypatch):
    expected = outcomes(tmp_path)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(expected)))
    monkeypatch.setattr(kafka.subprocess, "run", run)
    result = kafka.verify_outcomes(["docker", "compose", "-p", "isolated"], {}, tmp_path)
    assert result["graded_outcomes"] == result["recommendations_outcomes"] == 8
    assert result["legacy_listener"] == "closed"
    assert result["clients"] == ["entities", "tasks", "recommendations", "sandbox"]
    first, probe = run.call_args_list
    assert first.args[0][:7] == ["docker", "compose", "-p", "isolated", "exec", "-T", "recommendations-db"]
    assert first.kwargs["timeout"] == 10
    assert probe.args[0][4:] == [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "python",
        "test",
        "-c",
        kafka.FINAL_LISTENER_PROBE,
    ]
    assert probe.kwargs["timeout"] == 30


def test_failed_network_probe_never_produces_a_success_receipt(tmp_path, monkeypatch):
    expected = outcomes(tmp_path)
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout=json.dumps(expected)),
            subprocess.CompletedProcess([], 1),
        ]
    )
    monkeypatch.setattr(kafka.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="network probe failed"):
        kafka.verify_outcomes(["docker", "compose"], {}, tmp_path)


def test_skipped_scenarios_cannot_produce_a_success_receipt(tmp_path):
    with pytest.raises(RuntimeError, match="Missing"):
        kafka.verify_outcomes([], {}, tmp_path)


def test_sql_cannot_include_unvalidated_submission_ids(tmp_path, monkeypatch):
    outcomes(tmp_path)
    path = tmp_path / "kafka-outcomes-go.json"
    entries = json.loads(path.read_text())
    entries[0]["submission_id"] = "'); SELECT secret; --"
    path.write_text(json.dumps(entries))
    run = Mock()
    monkeypatch.setattr(kafka.subprocess, "run", run)
    with pytest.raises(ValueError):
        kafka.verify_outcomes([], {}, tmp_path)
    run.assert_not_called()


def test_incomplete_projection_never_counts_as_success(tmp_path, monkeypatch):
    outcomes(tmp_path)
    monkeypatch.setattr(kafka.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 0, stdout="{}")))
    monkeypatch.setattr(kafka.time, "monotonic", Mock(side_effect=[0, 41]))
    with pytest.raises(RuntimeError, match="did not persist"):
        kafka.verify_outcomes([], {}, tmp_path)
