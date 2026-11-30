from __future__ import annotations

import subprocess
import sys
from collections.abc import Mapping, Sequence

if __package__:
    from .check_evidence import verify_console
else:
    from check_evidence import verify_console

_MAX_OUTPUT_BYTES = 16 << 20


def run_checked_output(command: Sequence[str], *, env: Mapping[str, str], secrets: list[str]) -> int:
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as process:
        assert process.stdout is not None
        output = process.stdout.read(_MAX_OUTPUT_BYTES + 1)
        if len(output) > _MAX_OUTPUT_BYTES:
            process.kill()
            raise RuntimeError("Test console exceeded the output limit; output withheld")
        returncode = process.wait()

    verify_console(output, secrets)
    sys.stdout.buffer.write(output)
    sys.stdout.buffer.flush()
    return returncode
