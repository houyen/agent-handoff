"""A SessionTransport whose 'host' is a directory, so several processes (and a killed one) share one truth.

The delivery log is the host's memory: reconcile answers from it, exactly like a real host would.
Crash hooks let a test kill the process before or right after the delivery is recorded.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from support import SRC  # noqa: F401

from agent_handoff.errors import TransportError
from agent_handoff.transport import (
    AGENT_KINDS,
    Presence,
    Receipt,
    ReconcileResult,
    TargetInfo,
    TargetKind,
    Tri,
)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class FileTransport:
    def __init__(self, root: Path, crash_point: str = "none", absence_provable: bool = True):
        self.root = Path(root)
        self.crash_point = crash_point  # none | before_send | after_send
        self.absence_provable = absence_provable
        self.root.mkdir(parents=True, exist_ok=True)

    # ---- test-side helpers ----------------------------------------------------------------

    def set_targets(self, targets: dict[str, str]) -> None:
        (self.root / "targets.json").write_text(json.dumps(targets), encoding="utf-8")

    def deliveries(self, session_ref: str) -> list[dict]:
        path = self.root / f"deliveries-{session_ref}.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    # ---- SessionTransport -----------------------------------------------------------------

    def _kinds(self) -> dict[str, str]:
        path = self.root / "targets.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def describe(self, session_ref: str) -> TargetInfo:
        kind = self._kinds().get(session_ref)
        if kind is None:
            return TargetInfo(session_ref, TargetKind.UNKNOWN, live=False)
        return TargetInfo(session_ref, TargetKind(kind), live=True)

    def _find(self, session_ref: str, request_id: str) -> dict | None:
        return next((d for d in self.deliveries(session_ref) if d["request_id"] == request_id), None)

    def send(self, session_ref: str, text: str, request_id: str) -> Receipt:
        known = self._find(session_ref, request_id)
        if known is not None:
            if known["text_hash"] != _text_hash(text):
                raise TransportError("request id reused with different input", code="request_mismatch")
            return self._receipt(request_id)
        info = self.describe(session_ref)
        if not info.live:
            raise TransportError("target is not live", code="not_writable")
        if info.kind not in AGENT_KINDS:
            raise TransportError("target is not an agent", code="unsupported_target")
        if self.crash_point == "before_send":
            os._exit(137)
        with open(self.root / f"deliveries-{session_ref}.log", "a", encoding="utf-8") as log:
            log.write(json.dumps({"request_id": request_id, "text_hash": _text_hash(text)}) + "\n")
            log.flush()
            os.fsync(log.fileno())
        if self.crash_point == "after_send":
            os._exit(137)
        return self._receipt(request_id)

    def reconcile(self, session_ref: str, request_id: str) -> ReconcileResult:
        if self._find(session_ref, request_id) is not None:
            return ReconcileResult(Presence.DELIVERED, receipt=self._receipt(request_id))
        if self.absence_provable:
            return ReconcileResult(Presence.ABSENT, absence_is_proof=True)
        return ReconcileResult(Presence.UNKNOWN)

    @staticmethod
    def _receipt(request_id: str) -> Receipt:
        return Receipt(request_id=request_id, accepted=Tri.YES, submitted=Tri.YES, started=Tri.YES, detail="file")
