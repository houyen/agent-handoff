"""Content-addressed blob storage. A blob is immutable: its file name is its sha256."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import ArtifactMissing, ChecksumMismatch, InvalidInput
from .store import Store

CHUNK_BYTES = 1024 * 1024
DEFAULT_MAX_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class BlobInfo:
    sha256: str
    size_bytes: int


def blob_path(store: Store, sha256: str) -> Path:
    return store.blob_dir / sha256[:2] / sha256


def store_blob(store: Store, source: Path | str, max_bytes: int = DEFAULT_MAX_BYTES) -> BlobInfo:
    """Copy `source` into the blob store.

    The copy goes to a temp file on the same filesystem, is fsynced, then renamed into place, so a
    reader never sees a half-written blob. A crash leaves at most an unreferenced temp or blob file.
    """
    src = Path(source).expanduser().resolve()
    if not src.is_file():
        raise InvalidInput(f"not a regular file: {src}")

    digest = hashlib.sha256()
    size = 0
    fd, tmp_name = tempfile.mkstemp(dir=store.tmp_dir, prefix="blob-")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as handle:
            while chunk := handle.read(CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    raise InvalidInput(f"file is larger than the {max_bytes} byte limit")
                digest.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        sha = digest.hexdigest()
        dest = blob_path(store, sha)
        if dest.exists():
            os.unlink(tmp_name)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(tmp_name, 0o444)
            os.replace(tmp_name, dest)
        return BlobInfo(sha256=sha, size_bytes=size)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def verify_blob(store: Store, sha256: str) -> Path:
    """Return the blob path after re-hashing it. Raise on a missing file or a changed content."""
    path = blob_path(store, sha256)
    if not path.is_file():
        raise ArtifactMissing(f"blob {sha256} is not in the store")
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            digest.update(chunk)
    if digest.hexdigest() != sha256:
        raise ChecksumMismatch(f"blob {sha256} content does not match its checksum")
    return path


def list_blob_hashes(store: Store) -> set[str]:
    return {p.name for p in store.blob_dir.glob("*/*") if p.is_file()}


def quick_check(store: Store, sha256: str, size_bytes: int) -> str:
    """Cheap health check used when listing many cards: 'ok', 'missing' or 'corrupt' (size differs).

    It does not re-hash; a same-size change is only caught by `verify_blob`, which runs before any send
    and when a card is opened.
    """
    path = blob_path(store, sha256)
    if not path.is_file():
        return "missing"
    return "ok" if path.stat().st_size == size_bytes else "corrupt"
