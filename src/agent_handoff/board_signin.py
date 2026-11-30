"""The board's user token, kept in the data folder so the board URL survives a restart.

The token lives in `service.json` (mode 0600, inside a 0700 folder). Delete the file to issue a new token.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
from pathlib import Path

FILE_NAME = "service.json"
KEY = "user_token"
MIN_LENGTH = 32


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_private(path: Path, data: dict) -> None:
    handle, tmp_name = tempfile.mkstemp(prefix=".service-", dir=path.parent)
    try:
        if os.name == "posix":
            os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def load_or_create(home: Path | str) -> str:
    """Return the stored token, creating or replacing it when it is missing or too weak."""
    home = Path(home).expanduser()
    home.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(home, 0o700)
    path = home / FILE_NAME
    data = _read(path)
    token = data.get(KEY)
    if isinstance(token, str) and len(token) >= MIN_LENGTH:
        if os.name == "posix":
            os.chmod(path, 0o600)
        return token
    data[KEY] = secrets.token_urlsafe(32)
    _write_private(path, data)
    return data[KEY]
