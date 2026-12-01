"""Проверка Kafka-событий, ACL и offsets после рестарта на отдельном TLS-стенде."""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from uuid import UUID

if __package__:
    from . import graded_kafka
    from .check_evidence import configured_secrets, verify_console
    from .checked_output import run_checked_output
else:
    import graded_kafka
    from check_evidence import configured_secrets, verify_console
    from checked_output import run_checked_output

CLIENTS = ("entities", "tasks", "recommendations", "sandbox", "content", "feed")
GROUPS = {"feed-v1", "tasks-code-results-v1", "sandbox-code-execution-v1", "recommendations-learning-evidence-v1"}
_TOOLS = {
    "kafka-console-producer",
    "kafka-console-consumer",
    "kafka-consumer-groups",
    "kafka-get-offsets",
    "kafka-acls",
}
_PROBE = """set -eu
umask 077
properties=$(mktemp)
trap 'rm -f -- "$properties"' EXIT
cat > "$properties"
tool=$1
flag=$2
shift 2
if [ "$tool" = kafka-console-producer ]; then
    printf 'acl-probe\\n' | timeout 20 "/opt/kafka/bin/$tool.sh" --bootstrap-server kafka:9094 "$flag" "$properties" "$@"
else
    timeout 20 "/opt/kafka/bin/$tool.sh" --bootstrap-server kafka:9094 "$flag" "$properties" "$@"
fi
"""


def activity_receipt(path: Path) -> dict:
    if not path.is_file() or path.stat().st_size > 8192:
        raise RuntimeError("Missing bounded activity client receipt")
    value = json.loads(path.read_text(encoding="utf-8"))
    keys = {"material_id", "revision_id", "topic_id", "task_id", "feed_task_id", "feed_catalog_id"}
    if not isinstance(value, dict) or set(value) != keys:
        raise RuntimeError("Incomplete activity client receipt")
    try:
        identifiers = {key: UUID(value[key]) for key in keys}
    except (ValueError, TypeError, AttributeError):
        raise RuntimeError("Invalid activity client identity") from None
    if any(not identifier.int for identifier in identifiers.values()):
        raise RuntimeError("Empty activity client identity")
    return {key: str(identifier) for key, identifier in identifiers.items()}


def client_properties(role: str, values: dict) -> str:
    if role == "sandbox":
        password = Path(values["GRADED_KAFKA_WORKER_PASSWORD"]).read_text(encoding="ascii")
        mechanism, login = "SCRAM-SHA-256", "scram.ScramLoginModule"
    else:
        selected = "ADMIN" if role == "catalog_admin" else role.upper()
        if selected not in graded_kafka._CREDENTIALS or selected == "BROKER":
            raise RuntimeError("Unexpected probe principal")
        password = values[graded_kafka.credential_key(selected)]
        mechanism, login = "PLAIN", "plain.PlainLoginModule"
    if not re.fullmatch(r"[a-f0-9]{64}", password) or role not in {*CLIENTS, "catalog_admin"}:
        raise RuntimeError("Invalid probe identity")
    return (
        f"security.protocol=SASL_SSL\nsasl.mechanism={mechanism}\n"
        "ssl.truststore.type=PEM\nssl.truststore.location=/run/kafka/ca.pem\n"
        "ssl.endpoint.identification.algorithm=https\nrequest.timeout.ms=5000\ndefault.api.timeout.ms=15000\n"
        f'sasl.jaas.config=org.apache.kafka.common.security.{login} required username="{role}" password="{password}";\n'
    )


def kafka_command(
    compose: list[str], env: dict, values: dict, tool: str, role: str, *args: str
) -> subprocess.CompletedProcess:
    if tool not in _TOOLS:
        raise RuntimeError("Unexpected Kafka probe command")
    result = subprocess.run(
        [*compose, "exec", "-T", "kafka", "sh", "-c", _PROBE, "sh", tool, "--command-config", *args],
        input=client_properties(role, values),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    verify_console((result.stdout + result.stderr).encode(), probe_secrets(env, values))
    return result


def probe_secrets(env: dict, values: dict) -> list[str]:
    secrets = configured_secrets({**env, **values})
    if password_file := values.get("GRADED_KAFKA_WORKER_PASSWORD"):
        secrets.append(Path(password_file).read_text(encoding="ascii"))
    return secrets + list(graded_kafka._PRIVATE_KEY_MARKERS)


def read_group_offsets(output: str) -> dict[tuple[str, str, int], int]:
    result = {}
    found = set()
    for line in output.splitlines():
        cells = line.split()
        if not cells or cells[0] not in GROUPS:
            continue
        if len(cells) < 6:
            raise RuntimeError("Incomplete consumer group position")
        group, topic, partition, committed, end, lag = cells[:6]
        if committed in {"-", "0"} and end == "0":
            continue
        if not all(re.fullmatch(r"[0-9]+", item) for item in (partition, committed, end, lag)):
            raise RuntimeError("Unverified consumer group position")
        if int(lag) != 0 or int(committed) != int(end):
            raise RuntimeError("Kafka activity clients have not caught up")
        key = group, topic, int(partition)
        if key in result:
            raise RuntimeError("Duplicate consumer group position")
        result[key] = int(committed)
        found.add(group)
    if found != GROUPS:
        raise RuntimeError("Missing active Kafka consumer groups")
    return result


def group_offsets(compose: list[str], env: dict, values: dict) -> dict:
    deadline = time.monotonic() + 45
    while True:
        reply = kafka_command(
            compose, env, values, "kafka-consumer-groups", "catalog_admin", "--all-groups", "--describe", "--offsets"
        )
        if reply.returncode == 0:
            try:
                return read_group_offsets(reply.stdout)
            except RuntimeError:
                pass
        if time.monotonic() >= deadline:
            raise RuntimeError("Cannot verify the live Kafka consumer positions")
        time.sleep(1)


def verify_content_delivery(compose: list[str], env: dict, values: dict, receipts: list[dict]) -> int:
    topic = "content.content-item-events"
    offsets = kafka_command(
        compose, env, values, "kafka-get-offsets", "catalog_admin", "--topic", topic, "--time", "-1"
    )
    match = re.fullmatch(re.escape(topic) + r":0:([0-9]+)\s*", offsets.stdout)
    if offsets.returncode != 0 or match is None or not 1 <= int(match[1]) <= 100:
        raise RuntimeError("Unexpected bounded Content Kafka partition")
    messages = kafka_command(
        compose,
        env,
        values,
        "kafka-console-consumer",
        "catalog_admin",
        "--topic",
        topic,
        "--partition",
        "0",
        "--offset",
        "earliest",
        "--max-messages",
        match[1],
        "--timeout-ms",
        "15000",
    )
    if messages.returncode != 0:
        raise RuntimeError("Cannot read the actual Content Kafka events")
    events = content_events(messages.stdout, int(match[1]))
    created, revisions = set(), set()
    for event in events:
        if event.get("event") == "content_item.created":
            created.add(str(UUID(event["item"]["ID"])))
        elif event.get("event") == "content_revision.created":
            revision = event["revision"]
            revisions.add((str(UUID(revision["ContentItemID"])), str(UUID(revision["ID"]))))
    if any(
        row["material_id"] not in created or (row["material_id"], row["revision_id"]) not in revisions
        for row in receipts
    ):
        raise RuntimeError("Content did not deliver the requested draft and revision events")
    return int(match[1])


def content_events(output: str, expected: int) -> list[dict]:
    if len(output) > 1024 * 1024 or not 1 <= expected <= 100:
        raise RuntimeError("Unexpected Content Kafka output size")
    decoder = json.JSONDecoder()
    events = []
    position = 0
    while position < len(output):
        if output[position].isspace():
            position += 1
            continue
        try:
            event, position = decoder.raw_decode(output, position)
        except ValueError:
            raise RuntimeError("Content Kafka output contains a non-JSON record") from None
        if not isinstance(event, dict) or len(events) >= expected:
            raise RuntimeError("Unexpected Content Kafka record count")
        events.append(event)
    if len(events) != expected:
        raise RuntimeError("Content Kafka record count does not match the partition")
    return events


def verify_acl_boundaries(compose: list[str], env: dict, values: dict) -> None:
    forbidden = {
        "entities": "code-execution.results.v1",
        "tasks": "catalog.activity.v1",
        "content": "code-execution.requests.v1",
        "recommendations": "code-execution.requests.v1",
        "sandbox": "catalog.activity.v1",
        "feed": "catalog.activity.v1",
    }
    for role, topic in forbidden.items():
        # Проба Write не должна требовать кластерных прав InitProducerId у Feed.
        reply = kafka_command(
            compose,
            env,
            values,
            "kafka-console-producer",
            role,
            "--topic",
            topic,
            "--sync",
            "--command-property",
            "max.block.ms=5000",
            "--command-property",
            "delivery.timeout.ms=8000",
            "--command-property",
            "enable.idempotence=false",
        )
        if "TopicAuthorizationException" not in reply.stderr + reply.stdout:
            raise RuntimeError(f"Kafka foreign-topic rejection was not verified for {role}")
    reply = kafka_command(
        compose, env, values, "kafka-acls", "catalog_admin", "--list", "--principal", "User:ANONYMOUS"
    )
    if reply.returncode != 0 or "principal=User:ANONYMOUS" in reply.stdout:
        raise RuntimeError("Legacy anonymous Kafka ACLs remain")


def verify_restart(compose: list[str], env: dict, values: dict, evidence: Path) -> dict:
    before_activity = activity_receipt(evidence / "kafka-activity-before.json")
    verify_content_delivery(compose, env, values, [before_activity])
    before = group_offsets(compose, env, values)
    verify_acl_boundaries(compose, env, values)
    for language in ("python", "go"):
        path = evidence / f"kafka-outcomes-{language}.json"
        (evidence / f"kafka-before-outcomes-{language}.json").write_bytes(path.read_bytes())
    for action in (["restart", *CLIENTS], ["up", "-d", "--no-deps", "--wait", *CLIENTS]):
        reply = subprocess.run([*compose, *action], env=env, capture_output=True, text=True, timeout=120, check=False)
        if reply.returncode != 0:
            raise RuntimeError("Named Kafka clients did not restart cleanly")
    cases = [
        f"tests/test_programming_flow.py::test_samples_and_graded_on_the_real_judge[{language}]"
        for language in ("python", "go")
    ]
    cases.append("tests/test_kafka_activity.py::test_feed_and_content_delivery")
    command = [
        *compose,
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "-e",
        "GRADED_KAFKA_TLS=1",
        "-e",
        "GRADED_KAFKA_PHASE=after",
        "test",
        "python",
        "-m",
        "pytest",
        "--tb=short",
        *cases,
    ]
    if run_checked_output(command, env=env, secrets=probe_secrets(env, values)) != 0:
        raise RuntimeError("Service scenarios did not pass after the Kafka client restart")
    after_activity = activity_receipt(evidence / "kafka-activity-after.json")
    delivered = verify_content_delivery(compose, env, values, [before_activity, after_activity])
    after_outcomes = graded_kafka.verify_outcomes(compose, env, evidence)
    after = group_offsets(compose, env, values)
    if set(before) != set(after) or any(after[key] < offset for key, offset in before.items()):
        raise RuntimeError("Consumer progress was reset by the client restart")
    return {
        "clients": list(CLIENTS),
        "foreign_topic_rejections": len(CLIENTS),
        "anonymous_acls": "absent",
        "content_events": delivered,
        "activity_before": before_activity,
        "activity_after": after_activity,
        "positions": [
            {"group": key[0], "topic": key[1], "partition": key[2], "before": offset, "after": after[key]}
            for key, offset in sorted(before.items())
        ],
        "graded_after_restart": after_outcomes["graded_outcomes"],
    }
