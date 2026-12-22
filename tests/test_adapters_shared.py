"""The code the adapter wrappers share (`adapters/shared/`, ADR-0040)."""

import io
import json
import socket
import subprocess
import threading
from collections.abc import Sequence
from pathlib import Path

import pytest

from adapters.shared.contract import (
    Artifact,
    WrapperError,
    outcome,
    read_input,
    read_replay,
    run_main,
    write_artifacts,
    write_records,
)
from adapters.shared.extraction import ExtractedText, ExtractionError, Trafilatura, extract_text
from adapters.shared.proxy import Proxy, ProxyError, parse_proxy, proxy_for_tool, socks5_connect
from adapters.shared.responses import retry_after
from vante.schema import HeaderRecord, SubjectOutcomeRecord, parse_record

HTML = b"<html><head><title>Team</title></head><body><p>Jane Doe runs Acme.</p></body></html>"
TRAFILATURA_OUTPUT = (
    Path(__file__).parent / "fixtures" / "archive-page" / "trafilatura-example.com.json"
).read_bytes()


# --- The contract ----------------------------------------------------------------------------


def test_records_are_written_after_the_header_as_jsonl() -> None:
    stdout = io.StringIO()

    write_records(
        stdout, [outcome("e1", "failed")], name="tool", version="1.0", contract_version="1.1"
    )

    header, failed = [parse_record(line) for line in stdout.getvalue().splitlines()]
    assert isinstance(header, HeaderRecord)
    assert (header.adapter.name, header.adapter.version) == ("tool", "1.0")
    assert isinstance(failed, SubjectOutcomeRecord)


def test_the_contract_version_is_the_wrappers_own() -> None:
    stdin = json.dumps({"contract_version": "2.0", "inputs": []})

    assert read_input(io.StringIO(stdin), "2.3").entities == ()
    with pytest.raises(WrapperError, match=r"2\.0 isn't supported; this wrapper speaks 1\.1"):
        read_input(io.StringIO(stdin), "1.1")


def test_an_artifact_that_cant_be_written_fails_the_run(tmp_path: Path) -> None:
    with pytest.raises(WrapperError, match=r"could not write raw\.json to /artifacts"):
        write_artifacts(tmp_path / "missing", [Artifact("raw.json", "application/json", b"{}")])


def test_a_failed_run_exits_1_and_says_why_on_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    def failing() -> None:
        raise WrapperError("it broke")

    assert run_main("tool", failing) == 1
    assert capsys.readouterr() == ("", "tool adapter: it broke\n")
    assert run_main("tool", lambda: None) == 0


def test_a_replay_is_read_only_when_the_environment_names_one(tmp_path: Path) -> None:
    recorded = tmp_path / "raw.jsonl"
    recorded.write_bytes(b"{}\n")

    assert read_replay({}) is None
    assert read_replay({"ADAPTER_REPLAY": str(recorded)}) == b"{}\n"
    with pytest.raises(WrapperError, match="could not read ADAPTER_REPLAY"):
        read_replay({"ADAPTER_REPLAY": str(tmp_path / "none")})


# --- Responses -------------------------------------------------------------------------------


def test_a_retry_after_date_counts_from_the_answers_date() -> None:
    headers = {
        "retry-after": "Sun, 20 Dec 2026 12:00:30 GMT",
        "date": "Sun, 20 Dec 2026 12:00:00 GMT",
    }

    assert retry_after(headers) == 30.0
    assert retry_after({"retry-after": "Sat, 01 Jan 2000 00:00:00 GMT"}) == 0
    assert retry_after({"retry-after": "soon"}) is None


# --- Text extraction -------------------------------------------------------------------------


def printing(stdout: bytes) -> Trafilatura:
    """A trafilatura command that prints `stdout`."""

    def run(argv: Sequence[str], page: bytes, timeout: float) -> subprocess.CompletedProcess[bytes]:
        del page, timeout
        return subprocess.CompletedProcess(argv, 0, stdout, b"")

    return run


def test_extract_text_returns_trafilaturas_text_and_title() -> None:
    extracted = extract_text(HTML, timeout=5, trafilatura=printing(TRAFILATURA_OUTPUT))

    assert extracted == ExtractedText(
        text=json.loads(TRAFILATURA_OUTPUT)["text"], title="Example Domain", raw=TRAFILATURA_OUTPUT
    )


@pytest.mark.parametrize(
    "stdout",
    [b"", b"  \n", b'{"text": "", "title": "Empty"}'],
)
def test_extract_text_finds_nothing_in_an_empty_result(stdout: bytes) -> None:
    assert extract_text(HTML, timeout=5, trafilatura=printing(stdout)) is None


def test_extract_text_drops_a_blank_title() -> None:
    fake = printing(b'{"text": "Body", "title": "  "}')

    assert extract_text(HTML, timeout=5, trafilatura=fake) == ExtractedText(
        text="Body", title=None, raw=b'{"text": "Body", "title": "  "}'
    )


@pytest.mark.parametrize("stdout", [b"not json", b"[]", b'{"title": "x"}'])
def test_extract_text_refuses_output_it_cant_read(stdout: bytes) -> None:
    with pytest.raises(ExtractionError):
        extract_text(HTML, timeout=5, trafilatura=printing(stdout))


def test_extract_text_reports_a_timeout() -> None:
    def slow(
        argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, timeout)

    with pytest.raises(ExtractionError, match="longer than 5s"):
        extract_text(HTML, timeout=5, trafilatura=slow)


# --- ADAPTER_PROXY ---------------------------------------------------------------------------


def test_a_tool_gets_the_proxy_unchanged_when_it_supports_the_scheme() -> None:
    env = {"ADAPTER_PROXY": "HTTPS://user:p%40ss@proxy.example"}

    assert proxy_for_tool(env, {"https"}) == env["ADAPTER_PROXY"]
    assert proxy_for_tool({}, {"https"}) == ""
    with pytest.raises(WrapperError, match="scheme 'https' isn't supported"):
        proxy_for_tool(env, {"http"})


def test_a_wrappers_own_requests_take_only_http_and_socks5h_proxies() -> None:
    assert parse_proxy("http://user:p%40ss@proxy.example") == Proxy(
        "http", "proxy.example", 8080, "user", "p@ss"
    )
    assert parse_proxy("socks5h://proxy.example").port == 1080
    for scheme in ("https", "socks5"):
        with pytest.raises(WrapperError, match="isn't supported"):
            parse_proxy(f"{scheme}://proxy.example:1080")


# --- The SOCKS proxy -------------------------------------------------------------------------


class SocksServer:
    """The proxy's end of a socket pair: checks the handshake and answers it."""

    def __init__(self, sock: socket.socket, *, method: int = 0, reply: int = 0) -> None:
        self.sock = sock
        self.method = method
        self.reply = reply
        self.received: list[bytes] = []
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            data += self.sock.recv(size - len(data))
        self.received.append(data)
        return data

    def serve(self) -> None:
        _, count = self.read(2)
        self.read(count)
        self.sock.sendall(bytes([5, self.method]))
        if self.method == 2:
            _, user_length = self.read(2)
            self.read(user_length)
            (password_length,) = self.read(1)
            self.read(password_length)
            self.sock.sendall(b"\x01\x00")
        elif self.method == 0xFF:
            return
        *_, length = self.read(5)
        self.read(length + 2)
        self.sock.sendall(bytes([5, self.reply, 0, 1, 10, 0, 0, 2, 0x1F, 0x90]))


def test_socks5_connect_sends_the_host_name_for_the_proxy_to_resolve() -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server)
        socks5_connect(client, "web.archive.org", 443, None, None)
        proxy.thread.join()

    assert proxy.received == [
        b"\x05\x01",
        b"\x00",
        b"\x05\x01\x00\x03\x0f",
        b"web.archive.org\x01\xbb",
    ]


def test_socks5_connect_authenticates_with_the_proxys_credentials() -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=2)
        socks5_connect(client, "web.archive.org", 443, "user", "secret")
        proxy.thread.join()

    assert proxy.received[:2] == [b"\x05\x02", b"\x00\x02"]
    assert proxy.received[2:6] == [b"\x01\x04", b"user", b"\x06", b"secret"]


@pytest.mark.parametrize(("method", "reply"), [(0xFF, 0), (0, 5)])
def test_socks5_connect_reports_a_refusal_without_naming_the_proxy(method: int, reply: int) -> None:
    client, server = socket.socketpair()
    with client, server:
        proxy = SocksServer(server, method=method, reply=reply)
        with pytest.raises(ProxyError, match="SOCKS proxy") as raised:
            socks5_connect(client, "web.archive.org", 443, None, None)
        proxy.thread.join()

    assert isinstance(raised.value, OSError)
