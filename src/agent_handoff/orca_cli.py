"""Thin wrapper around the `orca` command line. All Orca I/O goes through `OrcaCli.call`.

The runner is injectable so unit tests replay recorded JSON instead of touching a real Orca.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .errors import TransportError

DEFAULT_APP_BINARY = "/Applications/Orca.app/Contents/Resources/bin/orca"


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[list[str], float], RunResult]


def find_orca_binary() -> str:
    """Resolve the orca executable: explicit env var, the CLI dir Orca exports, the app bundle, then PATH."""
    candidates = [
        os.environ.get("AGENT_HANDOFF_ORCA_BIN"),
        str(Path(os.environ["ORCA_CLI_BIN_DIR"]) / "orca") if os.environ.get("ORCA_CLI_BIN_DIR") else None,
        DEFAULT_APP_BINARY,
        shutil.which("orca"),
    ]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise TransportError("orca executable not found", code="orca_not_found")


def subprocess_runner(argv: list[str], timeout_s: float) -> RunResult:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as error:
        raise TransportError(f"orca call timed out after {timeout_s:.0f}s", code="timeout") from error
    except OSError as error:
        raise TransportError(f"could not run orca: {error.strerror or error}", code="spawn_failed") from error
    return RunResult(completed.returncode, completed.stdout, completed.stderr)


_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _stable_code(value: object) -> str:
    """Host error codes pass through only when they look like identifiers; anything else becomes orca_error."""
    return value if isinstance(value, str) and _CODE_PATTERN.match(value) else "orca_error"


class OrcaCli:
    def __init__(self, binary: str | None = None, runner: Runner | None = None, timeout_s: float = 30.0):
        self._binary = binary
        self._runner = runner or subprocess_runner
        self._timeout_s = timeout_s

    @property
    def binary(self) -> str:
        if self._binary is None:
            self._binary = find_orca_binary()
        return self._binary

    def call(self, *args: str, timeout_s: float | None = None) -> dict:
        """Run `orca <args> --json` and return the `result` object. A failed envelope raises TransportError."""
        argv = [self.binary, *args, "--json"]
        completed = self._runner(argv, timeout_s if timeout_s is not None else self._timeout_s)
        try:
            envelope = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise TransportError(
                f"orca returned non-JSON output (exit {completed.returncode})", code="bad_output"
            ) from error
        if not isinstance(envelope, dict):
            raise TransportError("orca returned an unexpected JSON shape", code="bad_output")
        if not envelope.get("ok"):
            failure = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
            raise TransportError(
                str(failure.get("message") or "orca call failed"), code=_stable_code(failure.get("code"))
            )
        result = envelope.get("result")
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise TransportError("orca returned an unexpected result shape", code="bad_output")
        return result
