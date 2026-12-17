"""Detached subprocess runner for headless agent CLIs.

Spawned by SubprocessTransport via:
    python -m agent_handoff.subprocess_runner --record <path>

The prompt arrives on stdin and is forwarded to the agent's stdin without ever touching disk, argv, or logs.
After detaching into its own session, the runner starts the agent in a dedicated process group, atomically records
the agent's PID and start timestamp, waits for exit, and atomically records the exit code and end timestamp.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def write_record_atomic(path: Path, data: dict) -> None:
    """Atomically write a JSON record file with owner-only permissions."""
    _ensure_private_dir(path.parent)
    body = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def read_record(path: Path) -> dict | None:
    """Read a JSON record file, or return None if it does not exist."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return json.loads(raw)


def _proc_start_time(pid: int, *, allow_zombie: bool) -> str | None:
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        raw = stat_path.read_text(encoding="utf-8")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 2 :].split()
    if len(fields) <= 19:
        return None
    state = fields[0]
    if state == "Z" and not allow_zombie:
        return None
    return f"proc:{fields[19]}"


def _ps_start_time(pid: int, *, allow_zombie: bool) -> str | None:
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    try:
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=,lstart="],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    line = completed.stdout.strip()
    if not line:
        return None
    parts = line.split(None, 1)
    if len(parts) < 2:
        return None
    stat_code, lstart = parts[0], " ".join(parts[1].split())
    if not lstart:
        return None
    if stat_code.startswith("Z") and not allow_zombie:
        return None
    return lstart


def pid_start_time(pid: int, *, allow_zombie: bool = False) -> str | None:
    """Return a stable OS process start-time token for `pid`, or None if dead (or zombie unless allowed)."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    if Path("/proc").is_dir():
        return _proc_start_time(pid, allow_zombie=allow_zombie)
    return _ps_start_time(pid, allow_zombie=allow_zombie)


def is_same_process_alive(
    pid: int | None,
    expected_started_at: str | None,
    probe: Callable[[int], str | None] = pid_start_time,
) -> bool:
    """True only when `pid` is currently alive and its start time still matches `expected_started_at`."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    actual = probe(pid)
    if actual is None:
        return False
    if expected_started_at is not None and actual != expected_started_at:
        return False
    return True


def _detach_child() -> None:
    """Fork once more and start a new session so the runner outlives its parent with no zombies."""
    if not hasattr(os, "fork"):
        return
    pid = os.fork()
    if pid > 0:
        os._exit(0)
    os.setsid()
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        for fd in (0, 1, 2):
            try:
                os.dup2(devnull, fd)
            except OSError:
                pass
    finally:
        if devnull > 2:
            os.close(devnull)


def _open_log(log_path: Path):
    _ensure_private_dir(log_path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(log_path), flags, 0o600)
    return os.fdopen(fd, "wb")


def run_record(record_path: Path, prompt_bytes: bytes) -> int:
    record = read_record(record_path)
    if record is None:
        return 2
    argv = list(record["argv"])
    cwd = str(record["cwd"])
    log_path = Path(record["log_path"])

    log_stream = _open_log(log_path)
    try:
        agent = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=log_stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    except OSError as error:
        try:
            log_stream.write(f"failed to start subprocess: {error}\n".encode("utf-8", errors="replace"))
            log_stream.flush()
        finally:
            log_stream.close()
        record.update({
            "state": "failed_to_start",
            "ended_at": utc_now(),
            "error": str(error),
        })
        write_record_atomic(record_path, record)
        return 1
    finally:
        if not log_stream.closed:
            log_stream.close()

    started_token = pid_start_time(agent.pid, allow_zombie=True)
    record.update({
        "state": "running",
        "pid": agent.pid,
        "pid_started_at": started_token,
        "pgid": agent.pid,
        "started_at": utc_now(),
    })
    write_record_atomic(record_path, record)

    def _forward_term(_signum, _frame) -> None:
        try:
            os.killpg(agent.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, _forward_term)

    if agent.stdin is not None:
        try:
            if prompt_bytes:
                agent.stdin.write(prompt_bytes)
                agent.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                agent.stdin.close()
            except OSError:
                pass
    prompt_bytes = b""

    exit_code = agent.wait()
    record.update({
        "state": "exited",
        "exit_code": exit_code,
        "ended_at": utc_now(),
    })
    write_record_atomic(record_path, record)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent_handoff.subprocess_runner")
    parser.add_argument("--record", required=True, help="path to the durable subprocess request record")
    parser.add_argument("--foreground", action="store_true", help="do not fork into the background")
    args = parser.parse_args(argv)

    prompt_bytes = sys.stdin.buffer.read()
    if not args.foreground:
        _detach_child()
    return run_record(Path(args.record), prompt_bytes)


if __name__ == "__main__":
    raise SystemExit(main())
