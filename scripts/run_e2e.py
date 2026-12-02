"""Run API and real browser journeys against an already running dedicated stack.

Load generated credentials without putting them in argv/logs. This script never
starts/stops services and never removes databases. Browser accounts are synthetic.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

if __package__:
    from .check_evidence import configured_secrets, verify_evidence
    from .checked_output import run_checked_output
    from .release_stack import fingerprint, unique
else:
    from check_evidence import configured_secrets, verify_evidence
    from checked_output import run_checked_output
    from release_stack import fingerprint, unique


def ai_profile(infra: dict, receipt: Path | None, manifest: Path | None) -> bool:
    if (receipt is None) != (manifest is None):
        raise ValueError("Release receipt and manifest must be provided together")
    if receipt is None:
        value = os.environ.get("AI_ENABLED", infra.get("AI_ENABLED", "false"))
        if not isinstance(value, str) or value not in {"true", "false"}:
            raise ValueError("AI_ENABLED must be true or false")
        return value == "true"

    documents = []
    for path in (receipt, manifest):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("Invalid release evidence file")
        with path.open(encoding="utf-8") as source:
            document = json.load(source, object_pairs_hook=unique)
        if not isinstance(document, dict):
            raise ValueError("Release evidence must be an object")
        documents.append(document)
    observed, published = documents
    if observed.get("manifest_sha256") != fingerprint(published):
        raise ValueError("Browser profile does not match the published manifest")
    features = observed.get("features")
    enabled = features.get("ai_enabled") if isinstance(features, dict) else None
    if type(enabled) is not bool:
        raise ValueError("The observed release has no explicit AI profile")
    return enabled


def prepare_browser_fixture(api, infra: dict, cleanup: ExitStack, *, ai_enabled: bool):
    from src.scenario_data import ScenarioData

    data = ScenarioData(api, cleanup)
    student = data.user()
    if not student.password:
        raise RuntimeError("The synthetic student has no browser password")
    admin = api.login(infra["BOOTSTRAP_SUPERUSER_EMAIL"], infra["BOOTSTRAP_SUPERUSER_PASSWORD"])
    if not admin.is_superuser:
        raise RuntimeError("Browser setup requires the fixture superuser")
    suffix = secrets.token_hex(6)
    topic_title = f"00 Browser practice {suffix}"
    topic = api.create_topic(admin, topic_title)
    topic_id = UUID(topic["id"])
    if not topic_id.int:
        raise ValueError("Empty browser topic ID")

    def delete_topic():
        if api.delete_topic(admin, str(topic_id)) is not True:
            raise RuntimeError("Could not remove the browser topic")

    cleanup.callback(delete_topic)
    task_title = f"Browser practice {suffix}"
    task = data.task(
        admin,
        topic_id=str(topic_id),
        title=task_title,
        statement="Выберите 4",
        options=[("4", True), ("5", False)],
    )
    publication = api.change_task_status(admin, task.id, "published")
    if publication.get("status") != "published":
        raise RuntimeError("Browser practice fixture was not published")
    fixture = {
        "SIM_DEDICATED_STACK": "1",
        "SIM_BASE_URL": f"http://127.0.0.1:{infra.get('FRONTEND_PORT', '3000')}",
        "SIM_ADMIN_EMAIL": infra["BOOTSTRAP_SUPERUSER_EMAIL"],
        "SIM_ADMIN_PASSWORD": infra["BOOTSTRAP_SUPERUSER_PASSWORD"],
        "SIM_STUDENT_EMAIL": student.email,
        "SIM_STUDENT_PASSWORD": student.password,
        "SIM_TOPIC_ID": str(topic_id),
        "SIM_TOPIC_TITLE": topic_title,
        "SIM_TASK_ID": task.id,
        "SIM_TASK_TITLE": task_title,
        "SIM_AI_PLAN_ENABLED": "true" if ai_enabled else "false",
    }
    return fixture, [student.password, student.token, admin.token]


def write_private_fixture(path: Path, content: str) -> None:
    """Replace a fixture atomically with a mode-600 file; never follow symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".browser-fixture-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as output:
            output.write(content)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--infra-env", type=Path, required=True)
    parser.add_argument("--browser-env", type=Path, help="Optional mode-600 local fixture file")
    parser.add_argument("--release-receipt", type=Path)
    parser.add_argument("--release-manifest", type=Path)
    args = parser.parse_args()
    infra = dotenv_values(args.infra_env)
    if infra.get("SANDBOX_EXECUTOR_TYPE") != "gojudge":
        raise SystemExit("Full e2e requires the real gojudge executor")
    if os.environ.get("OVM_E2E_ISOLATED_STACK") != "1":
        raise SystemExit("Browser fixture setup requires OVM_E2E_ISOLATED_STACK=1")
    enabled = ai_profile(infra, args.release_receipt, args.release_manifest)
    env = os.environ.copy()
    for key in ("BOOTSTRAP_SUPERUSER_EMAIL", "BOOTSTRAP_SUPERUSER_PASSWORD"):
        if not infra.get(key):
            raise SystemExit(f"Missing {key} in infra env")
        env[key] = infra[key]
    env["BASE_URL"] = f"http://127.0.0.1:{infra.get('API_GATEWAY_PORT', '8081')}"
    os.environ.update(env)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.api.gateway import Gateway

    api = Gateway()
    results = []
    with ExitStack() as cleanup:
        fixture, generated_secrets = prepare_browser_fixture(api, infra, cleanup, ai_enabled=enabled)
        fixture_secrets = [*generated_secrets, *configured_secrets(infra)]
        env.update(fixture)
        if args.browser_env:
            import shlex

            write_private_fixture(
                args.browser_env, "\n".join(f"export {k}={shlex.quote(v)}" for k, v in fixture.items()) + "\n"
            )
            cleanup.pop_all()
        print("Running API scenarios", flush=True)
        results.append(
            run_checked_output(
                [sys.executable, "-m", "pytest", "-m", "e2e and not skip_ci", "--maxfail=5"],
                env=env,
                secrets=fixture_secrets,
            )
        )
        print("Running browser scenarios", flush=True)
        results.append(
            run_checked_output(
                ["npm", "--prefix", "user-simulation", "run", "test:live"],
                env=env,
                secrets=fixture_secrets,
            )
        )
    verify_evidence(
        [
            Path("allure-results"),
            Path("user-simulation/artifacts/live-results"),
            Path("user-simulation/artifacts/live-results.json"),
        ],
        fixture_secrets,
    )
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write("evidence_safe=true\n")
    return int(any(results))


if __name__ == "__main__":
    raise SystemExit(main())
