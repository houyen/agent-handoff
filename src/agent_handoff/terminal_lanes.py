"""Which terminal the board started for an agent profile running a given model in a given worktree.

A terminal running the Antigravity TUI retitles itself (observed: whatever title it was created with, it becomes the
command name), so the title cannot tell two models of the same profile apart. The board remembers the handle it
was given instead. The file sits next to the agent registry, is per machine (handles mean nothing elsewhere), and a
damaged or stale entry only costs one extra terminal, never a wrong send: the caller still checks the terminal.
"""

from .json_map import JsonMap


class LaneStore(JsonMap):
    pass
