"""The commands a dispatched agent runs to report back, over HTTP to the board service.

An agent that reports this way needs no access to the board's data folder: it holds a token that covers one attempt
and one card, and the service does the writing. Only the standard library is used, and nothing here opens the database.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .errors import BoardError

TIMEOUT_SECONDS = 60


class RemoteError(BoardError):
    """An answer from the service that is not a success, with the service's own error code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _settings(url: str | None, token: str | None) -> tuple[str, str]:
    base = (url or os.environ.get("AGENT_HANDOFF_URL") or "").rstrip("/")
    secret = token or os.environ.get("AGENT_HANDOFF_TOKEN") or ""
    if not base or not secret:
        raise RemoteError("missing_settings", "give --url and --token, or set AGENT_HANDOFF_URL and AGENT_HANDOFF_TOKEN")
    return base, secret


def _call(method: str, url: str, token: str, path: str, body: dict | None = None, client: str | None = None) -> tuple[bytes, str]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"X-Agent-Handoff-Token": token}
    if client:
        headers["X-Agent-Handoff-Client"] = client  # "ui" or "cli": lets the usage log tell a click from a command
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.read(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read().decode("utf-8"))["error"]
            raise RemoteError(str(detail.get("code", "http_error")), str(detail.get("message", ""))) from None
        except (ValueError, KeyError, AttributeError):
            raise RemoteError("http_error", f"the service answered {error.code}") from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise RemoteError("service_unreachable", f"cannot reach the board service at {url}") from None


def _result(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8")).get("result", {})


def add_artifact(url: str | None, token: str | None, attempt: str, file: str, kind: str, name: str | None) -> dict:
    base, secret = _settings(url, token)
    content = Path(file).read_bytes()
    file_name = name or Path(file).name
    # The same file for the same attempt is the same request, so a retry after a lost answer adds nothing twice.
    event_id = "remote-add-" + hashlib.sha256(attempt.encode() + b"\0" + file_name.encode() + b"\0" + content).hexdigest()[:24]
    body = {"name": file_name, "kind": kind, "content_b64": base64.b64encode(content).decode("ascii"), "event_id": event_id}
    return _result(_call("POST", base, secret, f"/api/attempts/{attempt}/artifacts", body)[0])


def get_artifact(url: str | None, token: str | None, artifact: str, version: int, name: str | None, to: str) -> dict:
    base, secret = _settings(url, token)
    raw, _ = _call("GET", base, secret, f"/api/artifacts/{artifact}/versions/{version}/content")
    folder = Path(to)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (Path(name).name if name else f"{artifact}-v{version}.bin")  # a name never leaves the folder
    target.write_bytes(raw)
    return {"artifact_id": artifact, "version": version, "path": str(target), "size_bytes": len(raw)}


def send_peer_message(url: str | None, token: str | None, attempt: str, body: str) -> dict:
    base, secret = _settings(url, token)
    # A new id for each call: writing the same words twice is two messages.
    return _result(_call("POST", base, secret, f"/api/attempts/{attempt}/peer-messages",
                         {"body": body, "event_id": f"remote-peer-{uuid.uuid4().hex}"})[0])


def complete_attempt(url: str | None, token: str | None, attempt: str, outcome: str, note: str | None) -> dict:
    base, secret = _settings(url, token)
    return _result(_call("POST", base, secret, f"/api/attempts/{attempt}/complete",
                         {"outcome": outcome, "note": note or ""})[0])
