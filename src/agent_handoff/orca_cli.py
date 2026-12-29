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


# Orchestration commands that act for a calling terminal (`--from`). Without one, Orca may pick whichever terminal
# looks active, so a worker's messages land in a user's own session. Checked against `orca orchestration <cmd> --help`.
SENDER_COMMANDS = frozenset({"run-create", "task-list", "worker-start", "dispatch", "dispatch-show", "reply", "send"})


_LONG_WORD = re.compile(r"[A-Za-z0-9_\-+=]{20,}")  # ids, tokens and digests
_ABSOLUTE_PATH = re.compile(r"(?<![\w.])~?/[^\s'\":,;]+")
_MAX_HINT = 200


def _plain_hint(text: str) -> str:
    """The last non-empty line of host output, without absolute paths or long opaque words, cut to a short length."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return _LONG_WORD.sub("<id>", _ABSOLUTE_PATH.sub("<path>", lines[-1]))[:_MAX_HINT]


def _unexplained_failure(args: tuple[str, ...], completed: RunResult, error: object) -> str:
    """What to say when the host refuses a call and gives no message. Names the command words only, never its values."""
    command = " ".join(word for word in args[:2] if not word.startswith("-"))
    hint = _plain_hint(error if isinstance(error, str) and error.strip() else completed.stderr or "")
    return f"orca {command} failed without a message (exit {completed.returncode})" + (f": {hint}" if hint else "")


class OrcaCli:
    def __init__(self, binary: str | None = None, runner: Runner | None = None, timeout_s: float = 30.0,
                 sender: Callable[[], str | None] | None = None, require_sender: bool | None = None):
        """`sender` returns the handle of the board's own Orca terminal; it wins over the calling terminal.
        `require_sender` refuses a sender command when no handle is known; it defaults to on for the real host."""
        self._binary = binary
        self._runner = runner or subprocess_runner
        self._timeout_s = timeout_s
        self._sender = sender
        self._require_sender = (runner is None) if require_sender is None else require_sender

    def _with_sender(self, args: tuple[str, ...]) -> tuple[str, ...]:
        if len(args) < 2 or args[0] != "orchestration" or args[1] not in SENDER_COMMANDS or "--from" in args:
            return args
        handle = self._sender() if self._sender is not None else None
        if not handle and self._require_sender:
            handle = os.environ.get("ORCA_TERMINAL_HANDLE")
        if handle:
            return (*args, "--from", handle)
        if self._require_sender:
            raise TransportError(
                "no Orca terminal to send orchestration commands from; nothing was sent", code="no_sender_terminal"
            )
        return args

    @property
    def binary(self) -> str:
        if self._binary is None:
            self._binary = find_orca_binary()
        return self._binary

    def call(self, *args: str, timeout_s: float | None = None) -> dict:
        """Run `orca <args> --json` and return the `result` object. A failed envelope raises TransportError."""
        argv = [self.binary, *self._with_sender(args), "--json"]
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
            message = failure.get("message") or _unexplained_failure(args, completed, envelope.get("error"))
            raise TransportError(str(message), code=_stable_code(failure.get("code")))
        result = envelope.get("result")
        if result is None:
            return {}
        if not isinstance(result, dict):
            raise TransportError("orca returned an unexpected result shape", code="bad_output")
        return result
