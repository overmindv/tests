"""Reject evidence containing credentials or private test data."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import quote

_JWT = re.compile(rb'eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}')
_S3_SIGNATURE = re.compile(rb'(?i)x-amz-signature(?:=|"(?:\s*,\s*"value")?\s*:\s*")[a-f0-9]{64}')
_PRIVATE_FIXTURE = re.compile(rb'fixture-private-[a-z]+-[0-9a-f]{32}')
_SESSION_COOKIE = re.compile(rb'\bovm_(?:session|refresh)=[A-Za-z0-9._-]+')
_PRIVATE_PATTERNS = (_JWT, _S3_SIGNATURE, _PRIVATE_FIXTURE, _SESSION_COOKIE)


def configured_secrets(settings: Mapping[str, str | None]) -> list[str]:
    return [value for key, value in settings.items()
            if value and any(part in key.upper() for part in ('PASSWORD', 'SECRET', 'TOKEN'))]


def _secret_variants(secrets: list[str]) -> set[bytes]:
    return {variant.encode() for value in secrets if value for variant in
            (value, quote(value, safe=''), json.dumps(value)[1:-1])}


def _verify(data: bytes, needles: set[bytes], source: str) -> None:
    if any(pattern.search(data) for pattern in _PRIVATE_PATTERNS) or any(needle in data for needle in needles):
        raise RuntimeError(f'Evidence privacy check failed in {source}; artifact upload is disabled')


def verify_diagnostics(text: str, secrets: list[str]) -> None:
    _verify(text.encode(), _secret_variants(secrets), 'diagnostics')


def verify_console(output: bytes, secrets: list[str]) -> None:
    _verify(output, _secret_variants(secrets), 'test console')


def verify_evidence(paths: list[Path], secrets: list[str]) -> None:
    needles = _secret_variants(secrets)
    for root in paths:
        for path in root.rglob('*') if root.is_dir() else [root]:
            if not path.is_file():
                continue
            _verify(os.fsencode(path.relative_to(root.parent)), needles, 'artifact path')
            _verify(path.read_bytes(), needles, 'artifact contents')
