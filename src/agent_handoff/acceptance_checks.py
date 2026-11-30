"""Run a machine acceptance criterion: a command the board itself executes after an attempt succeeded.

The agent says it is done; this is the board checking. The command comes from the step's acceptance criteria, which
only the user sets, and runs without a shell (the argument list is executed as given, so nothing is expanded or
chained), with no input, a time limit, and the board's own `AGENT_HANDOFF_*` variables removed. Only the exit code and
the last few hundred characters of output are kept.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

TAIL_CHARS = 400
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _text(data) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else (data or "")


def run_check(argv: list, cwd: Path | str | None, timeout_s: float) -> dict:
    """{"exit", "seconds", "timed_out", "tail"} for one command. Never raises: a command that cannot start is a failure."""
    started = time.monotonic()
    if cwd is None or not Path(cwd).is_dir():
        return {"exit": 126, "seconds": 0.0, "timed_out": False, "tail": "there is no working copy to run this in"}
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_HANDOFF_")}
    try:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, start_new_session=True)
    except FileNotFoundError:
        return {"exit": 127, "seconds": 0.0, "timed_out": False, "tail": f"{argv[0]}: command not found"}
    except OSError as error:
        return {"exit": 126, "seconds": 0.0, "timed_out": False, "tail": str(error)[:TAIL_CHARS]}
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(process.pid, signal.SIGKILL)  # the command and anything it started
        except OSError:
            process.kill()
        output, _ = process.communicate()
    code = 124 if timed_out else process.returncode
    tail = _ANSI.sub("", _text(output)).strip()[-TAIL_CHARS:]
    return {"exit": code, "seconds": round(time.monotonic() - started, 2), "timed_out": timed_out, "tail": tail}
