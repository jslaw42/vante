"""The archive-page adapter's wrapper, and fakes for the network and trafilatura it uses."""

import importlib
import json
from pathlib import Path
from types import ModuleType

import wrapper_support
from wrapper_support import Clock, printed

from adapters.shared.responses import Response
from archive_page.captures import cdx_url
from archive_page.client import Fetch
from vante.schema import (
    CONTRACT_VERSION,
    ContractRecord,
    parse_record,
)

# The directory name has a hyphen, so it can't be imported with an import statement.
wrapper: ModuleType = importlib.import_module("adapters.archive-page.wrapper")
FIXTURES = Path(__file__).parent / "fixtures" / "archive-page"
REPLAY = FIXTURES / "replay.json"
TRAFILATURA_OUTPUT = (FIXTURES / "trafilatura-example.com.json").read_bytes()
VERSION = "2.4.0"
PAGE = "https://example.com/"
CAPTURE = "https://web.archive.org/web/20261220040505id_/https://example.com/"
CDX_FOUND = (FIXTURES / "cdx-example.com.json").read_bytes()
CDX_EMPTY = b"[]\n"
HTML = b"<html><head><title>Team</title></head><body><p>Jane Doe runs Acme.</p></body></html>"


def adapter_input(*urls: str, settings: dict[str, object] | None = None) -> str:
    return json.dumps(
        {
            "contract_version": CONTRACT_VERSION,
            "inputs": [
                {"id": f"e{number}", "type": "url", "value": url}
                for number, url in enumerate(urls, start=1)
            ],
            "settings": {} if settings is None else settings,
        }
    )


class FakeTrafilatura(wrapper_support.FakeTrafilatura):
    def __init__(self, stdout: bytes = TRAFILATURA_OUTPUT, *, returncode: int = 0) -> None:
        super().__init__(stdout, returncode=returncode)


type Answer = Response | BaseException
"""A `Response`, or an exception to raise."""


class FakeNetwork:
    """Answers each URL from a script of responses, in order, and records the requests."""

    def __init__(self, script: dict[str, list[Answer]]) -> None:
        self.script = {url: list(answers) for url, answers in script.items()}
        self.requests: list[tuple[str, float]] = []

    def __call__(self, url: str, timeout: float) -> Response:
        self.requests.append((url, timeout))
        answers = self.script.get(url)
        assert answers is not None, f"unexpected request for {url}"
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [url for url, _ in self.requests]


def ok(body: bytes, content_type: str = "text/html; charset=utf-8", **headers: str) -> Response:
    named = {name.replace("_", "-"): value for name, value in headers.items()}
    return Response(200, {"content-type": content_type, **named}, body)


def found(url: str = PAGE, capture: str = CAPTURE, page: bytes = HTML) -> dict[str, list[Answer]]:
    return {cdx_url(url): [ok(CDX_FOUND, "application/json")], capture: [ok(page)]}


def output(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Fetch | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    return printed(
        lambda container: wrapper.run(
            container,
            fetch=fetch,
            trafilatura=trafilatura or FakeTrafilatura(),
            clock=clock or Clock(),
        ),
        stdin,
        {"ADAPTER_VERSION": VERSION, **env},
        tmp_path,
    )


def records_of(
    stdin: str,
    tmp_path: Path,
    *,
    fetch: Fetch | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> list[ContractRecord]:
    printed = output(stdin, tmp_path, fetch=fetch, trafilatura=trafilatura, clock=clock, **env)
    return [parse_record(line) for line in printed.splitlines()]
