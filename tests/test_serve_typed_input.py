"""`serve` in the foreground of an Orca terminal discards what is typed there. Real pseudo-terminals, fake data."""

from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import unittest

from support import SRC, TempDirTestCase

# A minimal job-control shell: leads the session that owns the terminal and moves the job on request.
SHELL = r"""
import fcntl, os, signal, subprocess, sys, termios
tty = int(sys.argv[1])
fcntl.ioctl(tty, termios.TIOCSCTTY, 0)
signal.signal(signal.SIGTTOU, signal.SIG_IGN)
job = subprocess.Popen(sys.argv[2:], stdin=tty, stdout=subprocess.PIPE, process_group=0, text=True,
                       preexec_fn=lambda: signal.signal(signal.SIGTTOU, signal.SIG_DFL))
print(job.pid, flush=True)
for line in sys.stdin:
    if line == "fg\n":
        os.tcsetpgrp(tty, job.pid)
    elif line == "bg\n":
        os.tcsetpgrp(tty, os.getpgrp())
    elif line == "ready\n":
        print(job.stdout.readline(), end="", flush=True)
        continue
    elif line == "wait\n":
        code = job.wait()
        os.tcsetpgrp(tty, os.getpgrp())
        print(code, flush=True)
        continue
    print("ok", flush=True)
"""

SERVE = "import sys; from agent_handoff import cli; cli.run(sys.argv[1:])"
# The job is moved to the background between the foreground check and the read.
SERVE_WITH_STALE_CHECK = "import os; os.tcgetpgrp = lambda fd: os.getpgrp(); " + SERVE


class ServeTypedInputTest(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
        self.env |= {"PYTHONPATH": str(SRC), "ORCA_TERMINAL_HANDLE": "term_fake", "AGENT_HANDOFF_NO_WORKSPACE": "1"}

    def serve_args(self, code: str) -> list[str]:
        return [sys.executable, "-c", code, "--home", str(self.home), "serve", "--port", "0", "--no-dispatch"]

    def start(self, *, foreground: bool, code: str = SERVE) -> None:
        self.master, self.tty = pty.openpty()
        self.addCleanup(os.close, self.tty)
        self.addCleanup(os.close, self.master)
        # Nobody reads the echo here, and macOS holds up the last close of a terminal with unread output.
        mode = termios.tcgetattr(self.tty)
        mode[3] &= ~termios.ECHO
        termios.tcsetattr(self.tty, termios.TCSANOW, mode)
        self.shell = subprocess.Popen(
            [sys.executable, "-c", SHELL, str(self.tty), *self.serve_args(code)], pass_fds=(self.tty,),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True, env=self.env,
        )
        self.addCleanup(self._end_shell)
        self.job = int(self.shell.stdout.readline())
        self.running = True
        self.ask("fg" if foreground else "bg")
        self.assertTrue(json.loads(self.ask("ready"))["ok"])

    def _end_shell(self) -> None:
        if self.running:
            os.kill(self.job, signal.SIGKILL)
        self.shell.kill()
        self.shell.communicate()

    def ask(self, command: str) -> str:
        self.shell.stdin.write(command + "\n")
        self.shell.stdin.flush()
        ready, _, _ = select.select([self.shell.stdout], [], [], 20)
        self.assertTrue(ready, f"no answer to {command!r}: the job is stopped or hung")
        return self.shell.stdout.readline().strip()

    def type(self, text: bytes) -> None:
        os.write(self.master, text)

    def queued(self) -> int:
        return struct.unpack("i", fcntl.ioctl(self.tty, termios.FIONREAD, b"\0" * 4))[0]

    def assert_swallowed(self) -> None:
        deadline = time.monotonic() + 10
        while self.queued():
            self.assertLess(time.monotonic(), deadline, "the typed line was never read")
            time.sleep(0.02)

    def wait_for_exit(self) -> None:
        self.assertEqual(self.ask("wait"), "0")
        self.running = False

    def left_for_the_shell(self) -> bytes:
        """What an interactive shell would find: it leaves line mode, so an unfinished line counts too."""
        mode = termios.tcgetattr(self.tty)
        mode[3] &= ~termios.ICANON
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 0, 0
        termios.tcsetattr(self.tty, termios.TCSANOW, mode)
        return os.read(self.tty, 4096)

    def test_foreground_swallows_lines_and_ctrl_c_stops_it(self):
        self.start(foreground=True)
        self.type(b"You have 1 orchestration message\n")
        self.assert_swallowed()
        self.type(b"\x04")  # Ctrl-D is an empty read, not the end of the terminal
        time.sleep(0.5)
        self.type(b"second line\n")
        self.assert_swallowed()
        self.type(b"\x03")
        self.wait_for_exit()
        self.assertEqual(self.left_for_the_shell(), b"")

    def test_an_unfinished_line_is_not_left_for_the_shell(self):
        self.start(foreground=True)
        self.type(b"rm -r half")
        os.kill(self.job, signal.SIGTERM)  # unlike Ctrl-C, this does not make the terminal drop its input
        self.wait_for_exit()
        self.assertEqual(self.left_for_the_shell(), b"")

    def test_background_leaves_the_line_for_the_shell_and_keeps_running(self):
        self.start(foreground=False)
        self.type(b"echo mine\n")
        time.sleep(1)
        os.kill(self.job, signal.SIGTERM)  # a job stopped by SIGTTIN or SIGTTOU would not exit
        self.wait_for_exit()
        self.assertEqual(self.left_for_the_shell(), b"echo mine\n")

    def test_it_follows_moves_between_foreground_and_background(self):
        self.start(foreground=True)
        self.type(b"one\n")
        self.assert_swallowed()
        self.ask("bg")
        self.type(b"for the shell\n")
        time.sleep(1)
        self.assertEqual(self.queued(), len(b"for the shell\n"))
        self.ask("fg")
        self.assert_swallowed()
        self.type(b"\x03")
        self.wait_for_exit()

    def test_losing_the_foreground_just_before_the_read_does_not_stop_it(self):
        self.start(foreground=False, code=SERVE_WITH_STALE_CHECK)
        self.type(b"echo mine\n")
        time.sleep(1)
        self.assertEqual(self.queued(), len(b"echo mine\n"))
        os.kill(self.job, signal.SIGTERM)
        self.wait_for_exit()

    def test_outside_orca_the_terminal_is_left_alone(self):
        del self.env["ORCA_TERMINAL_HANDLE"]
        self.start(foreground=True)
        self.type(b"echo mine\n")
        time.sleep(1)
        os.kill(self.job, signal.SIGTERM)
        self.wait_for_exit()
        self.assertEqual(self.left_for_the_shell(), b"echo mine\n")

    def test_piped_stdin_is_not_read(self):
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        os.write(write_end, b"for someone else\n")
        os.close(write_end)
        job = subprocess.Popen(self.serve_args(SERVE), stdin=read_end, stdout=subprocess.PIPE, text=True, env=self.env)
        try:
            self.assertTrue(json.loads(job.stdout.readline())["ok"])
            time.sleep(0.5)
            job.terminate()
            job.communicate(timeout=20)
        finally:
            job.kill()
        self.assertEqual(job.returncode, 0)
        self.assertEqual(os.read(read_end, 100), b"for someone else\n")


if __name__ == "__main__":
    unittest.main()
