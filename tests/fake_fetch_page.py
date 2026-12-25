"""The fetch-page adapter's wrapper, and fakes for the network, resolver and trafilatura it uses."""

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import wrapper_support
from fake_containers import FakeRun
from wrapper_support import Clock, printed, status

from adapters.shared.responses import Response
from fetch_page.network import Network, Request
from vante.config import FetchPageSettings
from vante.schema import (
    CONTRACT_VERSION,
    ArtifactRecord,
    ContractRecord,
    parse_record,
)

# The directory name has a hyphen, so it can't be imported with an import statement.
wrapper: ModuleType = importlib.import_module("adapters.fetch-page.wrapper")
FIXTURES = Path(__file__).parent / "fixtures" / "fetch-page"
TRAFILATURA_OUTPUT = (FIXTURES / "trafilatura-example.com.json").read_bytes()
VERSION = "2.4.0"
USER_AGENT = FetchPageSettings().user_agent
"""What vante sends unless configured otherwise."""
PAGE = "https://example.com/"
TEAM = "https://acme.example/team"
PUBLIC = "93.184.215.14"
HTML = b"<html><head><title>Team</title></head><body><p>Jane Doe runs Acme.</p></body></html>"


class FakeTrafilatura(wrapper_support.FakeTrafilatura):
    def __init__(self, stdout: bytes = TRAFILATURA_OUTPUT, *, returncode: int = 0) -> None:
        super().__init__(stdout, returncode=returncode)


type Answer = Response | BaseException
"""A `Response`, or an exception to raise."""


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
        self.requests: list[Request] = []
        self.clock = clock
        self.takes = takes

    def __call__(self, request: Request) -> Response:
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


def redirect(location: str, code: int = 302, **headers: str) -> Response:
    return status(code, location=location, **headers)


def adapter_input(
    *urls: str,
    settings: dict[str, object] | None = None,
    subject_hosts: list[str] | None = None,
) -> str:
    data: dict[str, object] = {
        "contract_version": CONTRACT_VERSION,
        "inputs": [
            {"id": f"e{number}", "type": "url", "value": url}
            for number, url in enumerate(urls, start=1)
        ],
        "settings": {"user_agent": USER_AGENT, **(settings or {})},
    }
    if subject_hosts is not None:
        data["subject_hosts"] = subject_hosts
    return json.dumps(data)


def public(*hosts: str) -> FakeResolver:
    """Every host in `hosts` resolves to one public address."""
    return FakeResolver({host: [PUBLIC] for host in hosts})


def page(
    body: bytes = HTML, content_type: str = "text/html; charset=utf-8", **headers: str
) -> Response:
    named = {name.replace("_", "-"): value for name, value in headers.items()}
    return Response(200, {"content-type": content_type, **named}, body)


def run_wrapper(
    stdin: str,
    tmp_path: Path,
    *,
    network: Network | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> str:
    """What the wrapper prints for `stdin`, with `ADAPTER_VERSION` and `env` set."""
    return printed(
        lambda container: wrapper.run(
            container,
            network=network,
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
    network: Network | None = None,
    trafilatura: FakeTrafilatura | None = None,
    clock: Clock | None = None,
    **env: str,
) -> list[ContractRecord]:
    printed = run_wrapper(
        stdin,
        tmp_path,
        network=network,
        trafilatura=trafilatura,
        clock=clock,
        **env,
    )
    return [parse_record(line) for line in printed.splitlines()]


def artifacts_of(records: list[ContractRecord]) -> dict[str, str]:
    return {r.path: r.media_type for r in records if isinstance(r, ArtifactRecord)}


def exchange(tmp_path: Path, subject: str = "e1") -> dict[str, Any]:
    return json.loads((tmp_path / "artifacts" / f"{subject}-exchange.json").read_text())


def fetch_page_output(run: FakeRun, network: Network, *, version: str) -> str:
    """What the fetch-page image prints for a run vante started, with `network` as its network."""
    return printed(
        lambda container: wrapper.run(container, network=network, trafilatura=FakeTrafilatura()),
        run.stdin.decode(),
        {"ADAPTER_VERSION": version},
        run.run_dir,
        artifacts=run.run_dir,
    )
