from __future__ import annotations

import json
import subprocess
from unittest.mock import Mock
from uuid import UUID

import pytest

from scripts import graded_activity as activity
from scripts import graded_kafka


def receipt():
    fields = ("material_id", "revision_id", "topic_id", "task_id", "feed_task_id", "feed_catalog_id")
    return {field: str(UUID(int=index)) for index, field in enumerate(fields, 1)}


def test_activity_receipt_requires_all_real_identities(tmp_path):
    path = tmp_path / "activity.json"
    expected = receipt()
    path.write_text(json.dumps(expected))
    assert activity.activity_receipt(path) == expected
    for bad in ("", "not-an-id", str(UUID(int=0)), None):
        path.write_text(json.dumps({**expected, "material_id": bad}))
        with pytest.raises(RuntimeError, match="identity"):
            activity.activity_receipt(path)
    path.write_text(json.dumps({**expected, "payload": "unexpected"}))
    with pytest.raises(RuntimeError, match="Incomplete"):
        activity.activity_receipt(path)


def group_rows():
    return "\n".join(f"{group} fixture.topic 0 4 4 0 member host client" for group in sorted(activity.GROUPS))


def test_group_positions_require_every_consumer_and_zero_lag():
    rows = group_rows()
    result = activity.read_group_offsets(rows)
    assert len(result) == len(activity.GROUPS)
    assert all(offset == 4 for offset in result.values())
    for invalid in (rows.replace("0 4 4 0", "0 3 4 1", 1), rows.splitlines()[0], rows + "\n" + rows.splitlines()[0]):
        with pytest.raises(RuntimeError):
            activity.read_group_offsets(invalid)


def test_client_probe_uses_stdin_and_never_secret_arguments(tmp_path, monkeypatch):
    values = {graded_kafka.credential_key(role): f"{i:064x}" for i, role in enumerate(graded_kafka._CREDENTIALS, 101)}
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout="", stderr=""))
    monkeypatch.setattr(activity.subprocess, "run", run)
    password = values[graded_kafka.credential_key("FEED")]
    activity.kafka_command(["docker", "compose"], {}, values, "kafka-acls", "feed", "--list")
    assert password not in str(run.call_args.args)
    assert password in run.call_args.kwargs["input"]
    assert "ssl.endpoint.identification.algorithm=https" in run.call_args.kwargs["input"]
    assert run.call_args.kwargs["timeout"] == 30
    with pytest.raises(RuntimeError, match="principal"):
        activity.client_properties("../admin", values)
    with pytest.raises(RuntimeError, match="command"):
        activity.kafka_command([], {}, values, "unexpected", "feed")


def test_content_delivery_requires_broker_records_not_only_outbox(monkeypatch):
    expected = receipt()
    missing_revision = [{"event": "content_item.created", "item": {"ID": expected["material_id"]}}]
    messages = json.dumps(missing_revision[0])
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout="content.content-item-events:0:1\n"),
            subprocess.CompletedProcess([], 0, stdout=messages),
        ]
    )
    monkeypatch.setattr(activity, "kafka_command", run)
    with pytest.raises(RuntimeError, match="did not deliver"):
        activity.verify_content_delivery([], {}, {}, [expected])


def test_content_records_allow_pretty_json_but_require_every_broker_record():
    events = [
        {"event": "content_item.created", "item": {"ID": str(UUID(int=1))}},
        {"event": "content_revision.created"},
    ]
    output = "\n\n".join(json.dumps(event, indent=2) for event in events) + "\n\n"
    assert activity.content_events(output, 2) == events
    for invalid, count in ((output, 1), (output, 3), ("[]", 1), ("not-json", 1)):
        with pytest.raises(RuntimeError):
            activity.content_events(invalid, count)


def test_foreign_topic_probe_requires_authorization_error(monkeypatch):
    monkeypatch.setattr(
        activity,
        "kafka_command",
        Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="connection failed")),
    )
    with pytest.raises(RuntimeError, match="rejection was not verified"):
        activity.verify_acl_boundaries([], {}, {})


def test_foreign_topic_probe_checks_all_clients_without_cluster_producer_grants(monkeypatch):
    denied = subprocess.CompletedProcess([], 1, stdout="", stderr="TopicAuthorizationException")
    run = Mock(side_effect=[*[denied] * len(activity.CLIENTS), subprocess.CompletedProcess([], 0, stdout="")])
    monkeypatch.setattr(activity, "kafka_command", run)
    activity.verify_acl_boundaries([], {}, {})
    probes = run.call_args_list[:-1]
    assert {call.args[4] for call in probes} == set(activity.CLIENTS)
    assert all("enable.idempotence=false" in call.args for call in probes)
    assert run.call_args.args[-1] == "User:ANONYMOUS"


def test_broker_cannot_print_a_credential(monkeypatch):
    password = "a" * 64
    values = {graded_kafka.credential_key("FEED"): password}
    monkeypatch.setattr(
        activity.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 1, stdout=password, stderr=""))
    )
    with pytest.raises(RuntimeError, match="privacy"):
        activity.kafka_command([], {"FEED_PASSWORD": password}, values, "kafka-acls", "feed", "--list")


def test_worker_file_password_is_checked_even_when_absent_from_environment(tmp_path, monkeypatch):
    password = "b" * 64
    path = tmp_path / "worker-password"
    path.write_text(password, encoding="ascii")
    values = {"GRADED_KAFKA_WORKER_PASSWORD": str(path)}
    monkeypatch.setattr(
        activity.subprocess, "run", Mock(return_value=subprocess.CompletedProcess([], 1, stdout=password, stderr=""))
    )
    assert password in activity.probe_secrets({}, values)
    with pytest.raises(RuntimeError, match="privacy"):
        activity.kafka_command([], {}, values, "kafka-acls", "sandbox", "--list")
