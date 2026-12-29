"""Domain errors. Each carries a stable `code` so CLI and API can report it without parsing text."""


class BoardError(Exception):
    code = "board_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotFound(BoardError):
    code = "not_found"


class InvalidInput(BoardError):
    code = "invalid_input"


class EventConflict(BoardError):
    """The same event id was reused for a different kind of operation."""

    code = "event_conflict"


class ArtifactMissing(BoardError):
    """The database knows the artifact version but its blob file is gone."""

    code = "artifact_missing"


class ChecksumMismatch(BoardError):
    """The blob file exists but its content no longer matches the recorded sha256."""

    code = "checksum_mismatch"


class TransportError(BoardError):
    """Delivery failure. `code` names the cause (request_mismatch, not_writable, unsupported_target, ...)."""

    code = "transport_error"

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class RevisionConflict(BoardError):
    """The card changed after the caller loaded it. `data` carries the current revision."""

    code = "revision_conflict"

    def __init__(self, message: str, data: dict | None = None):
        super().__init__(message)
        self.data = data or {}


class InputChanged(BoardError):
    """An artifact the user was looking at has a newer version. `data` lists what changed."""

    code = "input_changed"

    def __init__(self, message: str, data: dict | None = None):
        super().__init__(message)
        self.data = data or {}


class Forbidden(BoardError):
    code = "forbidden"


class VerifierNotIndependent(BoardError):
    """A verifier step was aimed at a session that already did work on the same card."""

    code = "verifier_not_independent"


class DatabaseUpgradeBlocked(BoardError):
    """The database needs a schema migration while a running service uses it."""

    code = "database_upgrade_blocked"
