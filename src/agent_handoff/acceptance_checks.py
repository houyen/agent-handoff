"""Run a machine acceptance criterion: a command the board itself executes after an attempt succeeded.

The agent says it is done; this is the board checking. The command comes from the step's acceptance criteria, which
only the user sets, and runs without a shell (the argument list is executed as given, so nothing is expanded or
chained), with no input, a time limit, and the board's own `AGENT_HANDOFF_*` variables removed. Output keeps a short
tail and, on failure, a bounded excerpt of recognized test diagnostics.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path

TAIL_CHARS = 400
FAILURE_OUTPUT_CHARS = 2000
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_EXCEPTION_LINE = re.compile(r"^(?:[\w.]*Error)(?::|$)")


def _text(data) -> str:
    return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else (data or "")


def _failure_excerpt(output: str, limit: int) -> str:
    lines = []
    seen = set()
    waiting_for_exception = False
    for line in output.splitlines():
        if line.startswith(("FAIL:", "ERROR:")):
            waiting_for_exception = True
        elif line.startswith("FAILED ") and not line.startswith("FAILED ("):
            waiting_for_exception = False
        elif waiting_for_exception and _EXCEPTION_LINE.match(line):
            waiting_for_exception = False
        else:
            if line.startswith(("======", "FAILED (")):
                waiting_for_exception = False
            continue
        if line in seen:
            continue
        seen.add(line)
        if lines:
            limit -= 1
        lines.append(line[:limit])
        limit -= len(lines[-1])
        if limit <= 1:
            break
    return "\n".join(lines)


def run_check(argv: list, cwd: Path | str | None, timeout_s: float) -> dict:
    """{"exit", "seconds", "timed_out", "tail"} for one command. Never raises: a command that cannot start is a failure."""
    started = time.monotonic()
    if cwd is None or not Path(cwd).is_dir():
        return {"exit": 126, "seconds": 0.0, "timed_out": False, "tail": "there is no working copy to run this in"}
    # The service's own import path must not leak in: a check with it imports the board's code, not the copy's.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("AGENT_HANDOFF_") and k not in ("PYTHONPATH", "PYTHONHOME")}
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
    clean_output = _ANSI.sub("", _text(output))
    tail = clean_output.strip()[-TAIL_CHARS:]
    if code:
        separator = "\n...\n"
        excerpt = _failure_excerpt(clean_output, FAILURE_OUTPUT_CHARS - len(separator) - len(tail))
        if excerpt:
            diagnostics = set(excerpt.splitlines())
            tail = "".join(line for line in tail.splitlines(keepends=True) if line.rstrip("\r\n") not in diagnostics)
            tail = excerpt + separator + tail if tail else excerpt
    return {"exit": code, "seconds": round(time.monotonic() - started, 2), "timed_out": timed_out, "tail": tail}
