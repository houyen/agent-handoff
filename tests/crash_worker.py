"""Run one dispatcher pass in its own process, optionally dying at a chosen point (used by the recovery tests).

Usage: crash_worker.py <board_home> <transport_root> <crash_point: none|before_send|after_send> [once|idle]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from file_transport import FileTransport  # noqa: E402

from agent_handoff.board import Board  # noqa: E402
from agent_handoff.dispatch import Dispatcher  # noqa: E402

home, root, crash_point = sys.argv[1], sys.argv[2], sys.argv[3]
mode = sys.argv[4] if len(sys.argv) > 4 else "once"
board = Board(home)
dispatcher = Dispatcher(board, {"file": FileTransport(Path(root), crash_point=crash_point)})
if mode == "idle":
    dispatcher.run_until_idle()
else:
    dispatcher.run_once()
board.close()
