"""The fetch-page adapter's wrapper, and fakes for the network, resolver and trafilatura it uses."""

import importlib
import subprocess
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

# The directory name has a hyphen, so it can't be imported with an import statement.
wrapper: ModuleType = importlib.import_module("adapters.fetch-page.wrapper")

FIXTURES = Path(__file__).parent / "fixtures" / "fetch-page"
TRAFILATURA_OUTPUT = (FIXTURES / "trafilatura-example.com.json").read_bytes()


class FakeTrafilatura:
    """Stands in for the trafilatura command: records each call and prints canned JSON."""

    def __init__(self, stdout: bytes = TRAFILATURA_OUTPUT, *, returncode: int = 0) -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.calls: list[tuple[list[str], bytes, float]] = []

    def __call__(
        self, argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((list(argv), page, timeout))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, b"")


class Clock:
    """A monotonic clock that only moves when the wrapper sleeps or a fake says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


type Answer = object
"""A `wrapper.Response`, or an exception to raise."""


class FakeNetwork:
    """Answers each URL from a script of responses, in order, and records the requests."""

    def __init__(
        self,
        script: dict[str, list[Answer]],
        *,
        clock: Clock | None = None,
        takes: float = 0.0,
    ) -> None:
        self.script = {url: list(answers) for url, answers in script.items()}
        self.requests: list[Any] = []
        self.clock = clock
        self.takes = takes

    def __call__(self, request: Any) -> object:
        self.requests.append(request)
        if self.clock is not None:
            self.clock.now += self.takes
        answers = self.script.get(request.url)
        assert answers is not None, f"unexpected request for {request.url}"
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [request.url for request in self.requests]


class FakeResolver:
    """Answers host names from a table, and records the lookups."""

    def __init__(self, table: dict[str, list[str]] | None = None) -> None:
        self.table = table or {}
        self.lookups: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        del port
        self.lookups.append(host)
        if host not in self.table:
            raise OSError("no such host")
        return self.table[host]


def status(code: int, **headers: str) -> object:
    return wrapper.Response(code, {name.replace("_", "-"): v for name, v in headers.items()}, b"")


def redirect(location: str, code: int = 302, **headers: str) -> object:
    return status(code, location=location, **headers)
