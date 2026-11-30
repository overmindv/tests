"""Save bounded, scrubbed Compose diagnostics without printing raw service logs."""
from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

from dotenv import dotenv_values

if __package__:
    from .check_evidence import verify_diagnostics
else:
    from check_evidence import verify_diagnostics

_JWT = re.compile(r'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}')


def sanitize(text: str, secrets: list[str]) -> str:
    import json
    from urllib.parse import quote

    variants = {variant for value in secrets if value for variant in
                (value, quote(value, safe=''), json.dumps(value)[1:-1])}
    for value in sorted(variants, key=len, reverse=True):
        text = text.replace(value, '[REDACTED]')
    return _JWT.sub('[REDACTED]', text)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--infra-env', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--project-name')
    parser.add_argument('--compose-file', type=Path, action='append', default=[])
    args = parser.parse_args()
    env_file = args.infra_env.resolve()
    secrets = [value for key, value in dotenv_values(env_file).items()
               if value and any(part in key.upper() for part in ('PASSWORD', 'SECRET', 'TOKEN'))]
    chunks = []
    compose = ['docker', 'compose', '--env-file', str(env_file), '--profile', 'sandbox', '--profile', 'gojudge']
    if args.project_name:
        compose.extend(['--project-name', args.project_name])
    for file in args.compose_file:
        compose.extend(['-f', str(file.resolve())])
    for arguments in (['ps', '--all'], ['logs', '--no-color', '--tail', '100']):
        command = [*compose, *arguments]
        result = subprocess.run(command, cwd=env_file.parent, text=True, capture_output=True, timeout=45)
        chunks.append(f"Command {' '.join(arguments)}; exit {result.returncode}\n" + result.stdout + result.stderr)
    cleaned = sanitize('\n'.join(chunks), secrets)
    verify_diagnostics(cleaned, secrets)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(cleaned, encoding='utf-8')
    print('Saved sanitized bounded service diagnostics')


if __name__ == '__main__':
    main()
