"""Content-addressed artifacts: redacted captures kept as `<project>/artifacts/<sha256>`
(ADR-0004, ADR-0014).

A file's name is the SHA-256 of its content, so storing the same bytes twice is a
no-op and a stored artifact can be checked against its name. Files are written
to a temporary name in the same directory and renamed into place, so a reader
never sees a partly written artifact. Stored artifacts are read-only.
"""

import hashlib
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

from vante.redaction import Redactor
from vante.store.models import ArtifactChangedError, UnknownIdError

DIRECTORY_NAME = "artifacts"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20


class ArtifactDirectory:
    """The artifacts of one project."""

    def __init__(self, project_dir: Path) -> None:
        self._dir = project_dir / DIRECTORY_NAME

    def put_bytes(self, data: bytes, *, redactor: Redactor | None = None) -> str:
        """Return the SHA-256 of the stored bytes after any UTF-8 redaction."""
        if redactor is not None and not redactor.is_empty:
            data = redactor.redact_bytes(data)
        return self._put(lambda out: out.write(data))

    def put_file(
        self, source: Path, *, redactor: Redactor | None = None, expected_sha256: str | None = None
    ) -> str:
        """Verify the original bytes and hash the redacted stream before publishing it.

        Raises `ArtifactChangedError` if the file's bytes don't have `expected_sha256`.
        """

        def copy(out: _HashingWriter) -> None:
            raw = hashlib.sha256()

            def chunks() -> Iterator[bytes]:
                with source.open("rb") as stream:
                    while chunk := stream.read(_CHUNK):
                        if expected_sha256 is not None:
                            raw.update(chunk)
                        yield chunk

            data = chunks()
            for chunk in data if redactor is None else redactor.redact_chunks(data):
                out.write(chunk)
            if expected_sha256 is not None and raw.hexdigest() != expected_sha256:
                raise ArtifactChangedError(f"{source} changed while it was stored")

        return self._put(copy)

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
