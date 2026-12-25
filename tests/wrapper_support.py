"""What the container adapters' tests share: the container a wrapper runs in, its clock and
trafilatura faked, and what the printed records say."""

import io
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import override

from adapters.shared import budget
from adapters.shared.contract import Container
from adapters.shared.responses import Response
from vante.schema import ContractRecord, EntityRecord, SubjectOutcomeRecord


class Clock(budget.Clock):
    """A monotonic clock that only moves when the wrapper sleeps or a fake says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    @override
    def __call__(self) -> float:
        return self.now

    @override
    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def printed(
    run: Callable[[Container], None],
    stdin: str,
    env: Mapping[str, str],
    tmp_path: Path,
    artifacts: Path | None = None,
) -> str:
    """What a wrapper's `run` prints for `stdin`, with `tmp_path` as its `/tmp` and `artifacts`,
    or else `tmp_path / "artifacts"`, as its run directory."""
    artifacts = artifacts or tmp_path / "artifacts"
    artifacts.mkdir(exist_ok=True)
    stdout = io.StringIO()
    run(Container(io.StringIO(stdin), stdout, env, artifacts, tmp_path))
    return stdout.getvalue()


class FakeTrafilatura:
    """Stands in for the trafilatura command: records each call and prints canned JSON."""

    def __init__(self, stdout: bytes, *, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[tuple[list[str], bytes, float]] = []

    def __call__(
        self, argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((list(argv), page, timeout))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, b"")


def status(code: int, **headers: str) -> Response:
    """An answer without a body."""
    return Response(code, {name.replace("_", "-"): v for name, v in headers.items()}, b"")


def outcomes(records: list[ContractRecord]) -> dict[str, str]:
    return {str(r.subject): r.status for r in records if isinstance(r, SubjectOutcomeRecord)}


def entities(records: list[ContractRecord]) -> list[EntityRecord]:
    return [r for r in records if isinstance(r, EntityRecord)]
