"""Content-addressed artifacts: raw captures kept as `<project>/artifacts/<sha256>` (ADR-0004).

A file's name is the SHA-256 of its content, so storing the same bytes twice is a
no-op and a stored artifact can be checked against its name. Files are written
to a temporary name in the same directory and renamed into place, so a reader
never sees a partly written artifact. Stored artifacts are read-only.
"""

import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import IO

from vante.store.models import UnknownIdError

DIRECTORY_NAME = "artifacts"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class ArtifactDirectory:
    """The artifacts of one project."""

    def __init__(self, project_dir: Path) -> None:
        self._dir = project_dir / DIRECTORY_NAME

    def put_bytes(self, data: bytes) -> str:
        """Store `data` and return its SHA-256."""
        return self._put(lambda out: out.write(data))

    def put_file(self, source: Path) -> str:
        """Store a copy of the file at `source` and return its SHA-256."""
        with source.open("rb") as stream:
            return self._put(lambda out: shutil.copyfileobj(stream, out, _CHUNK))

    def path(self, sha256: str) -> Path:
        """Where the artifact with this SHA-256 is. Raises `UnknownIdError` if it isn't stored."""
        if not _SHA256.fullmatch(sha256):
            raise ValueError(f"not a SHA-256 in lowercase hex: {sha256!r}")
        path = self._dir / sha256
        if not path.is_file():
            raise UnknownIdError(f"no artifact {sha256}")
        return path

    def _put(self, write: Callable[["_HashingWriter"], object]) -> str:
        try:
            self._dir.mkdir()
        except FileExistsError:
            pass
        else:
            _fsync_directory(self._dir.parent)  # persist the new artifacts/ entry itself
        with tempfile.NamedTemporaryFile(dir=self._dir, prefix=".incoming-", delete=False) as tmp:
            temporary = Path(tmp.name)
            try:
                hashing = _HashingWriter(tmp)
                write(hashing)
                tmp.flush()
                os.fsync(tmp.fileno())
            except BaseException:
                temporary.unlink(missing_ok=True)
                raise
        sha256 = hashing.hexdigest()
        final = self._dir / sha256
        if final.exists():
            temporary.unlink()
        else:
            temporary.chmod(0o444)
            temporary.replace(final)
            _fsync_directory(self._dir)  # persist the rename, not just the file's bytes
        return sha256


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _HashingWriter:
    """A binary file wrapper that hashes everything written through it."""

    def __init__(self, out: IO[bytes]) -> None:
        self._out = out
        self._hash = hashlib.sha256()

    def write(self, data: bytes) -> int:
        self._hash.update(data)
        return self._out.write(data)

    def hexdigest(self) -> str:
        return self._hash.hexdigest()
