"""The fetch-page wrapper's own HTTP client, against a server on the other end of a socket pair."""

import socket
import threading
from pathlib import Path
from typing import Any

import pytest
from fake_fetch_page import PUBLIC, TEAM, adapter_input, records_of

from adapters.shared.contract import WrapperError
from adapters.shared.proxy import Proxy, parse_proxy
from fetch_page.destination import Refused
from fetch_page.network import Request, _connect_any, _connection, live_fetch


class HttpServer:
    """The server's end of a socket pair: reads one request and sends a canned answer."""

    def __init__(self, sock: socket.socket, answer: bytes) -> None:
        self.sock = sock
        self.answer = answer
        self.request = b""
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def serve(self) -> None:
        with self.sock:
            while b"\r\n\r\n" not in self.request:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                self.request += chunk
            self.sock.sendall(self.answer)

    @property
    def head(self) -> list[str]:
        return self.request.decode().split("\r\n\r\n")[0].split("\r\n")


def serve(monkeypatch: pytest.MonkeyPatch, answer: bytes) -> tuple[HttpServer, list[object]]:
    """Connections the wrapper opens reach an `HttpServer`; returns it and what was dialled."""
    client, server = socket.socketpair()
    dialled: list[object] = []

    def connect(target: object, timeout: float | None = None, *args: object) -> socket.socket:
        dialled.append(target)
        return client

    monkeypatch.setattr(socket, "create_connection", connect)
    return HttpServer(server, answer), dialled


def answer(status_line: str, headers: dict[str, str], body: bytes = b"") -> bytes:
    lines = [status_line, *(f"{name}: {value}" for name, value in headers.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def test_a_direct_request_dials_the_checked_address_and_names_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, dialled = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "text/html", "Content-Length": "5"}, b"hello"),
    )
    request = Request("http://acme.example/team?x=1", {"User-Agent": "ua"}, (PUBLIC,), 30)

    response = live_fetch(None)(request)
    server.thread.join()

    assert dialled == [(PUBLIC, 80)]
    assert server.head[0] == "GET /team?x=1 HTTP/1.1"
    assert "Host: acme.example" in server.head
    assert "User-Agent: ua" in server.head
    assert (response.status, response.body) == (200, b"hello")


def test_a_chunked_body_is_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    # http.client closes the socket once the last chunk is in.
    chunks = b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"
    server, _ = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "text/plain", "Transfer-Encoding": "chunked"})
        + chunks,
    )
    request = Request("http://acme.example/notes.txt", {}, (PUBLIC,), 30)

    response = live_fetch(None)(request)
    server.thread.join()

    assert response.body == b"hello world"


class StallingServer:
    """The server's end of a socket pair: reads the request, sends `head`, then trickles a
    byte every 50 ms until the client hangs up or the test ends."""

    def __init__(self, sock: socket.socket, head: bytes = b"") -> None:
        self.sock = sock
        self.head = head
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.serve)
        self.thread.start()

    def serve(self) -> None:
        with self.sock:
            request = b""
            while b"\r\n\r\n" not in request:
                request += self.sock.recv(4096)
            try:
                self.sock.sendall(self.head)
                while not self.done.wait(0.05):
                    self.sock.sendall(b"x")
            except OSError:
                pass


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 100000\r\n\r\n",
    ],
    ids=["headers", "body"],
)
def test_a_server_that_trickles_cant_stretch_a_request_past_its_timeout(
    head: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    client, server_end = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: client)
    server = StallingServer(server_end, head)
    request = Request("http://acme.example/", {}, (PUBLIC,), 0.3)

    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            live_fetch(None)(request)
    finally:
        server.done.set()
        server.thread.join()

    assert time.monotonic() - started < 2


def test_every_checked_address_shares_one_connect_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    timeouts: list[float] = []

    def blackholed(target: object, timeout: float) -> socket.socket:
        timeouts.append(timeout)
        time.sleep(0.1)
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", blackholed)

    with pytest.raises(TimeoutError):
        _connect_any([PUBLIC, "93.184.215.15", "93.184.215.16"], 80, 0.15)

    assert timeouts[0] == pytest.approx(0.15, abs=0.01)
    assert len(timeouts) == 2
    assert timeouts[1] < 0.06


def test_the_body_of_an_answer_the_wrapper_wont_keep_isnt_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, _ = serve(
        monkeypatch,
        answer("HTTP/1.1 200 OK", {"Content-Type": "image/png", "Content-Length": "4"}, b"\x89PNG"),
    )
    request = Request("http://acme.example/logo", {}, (PUBLIC,), 30)

    response = live_fetch(None)(request)
    server.thread.join()

    assert (response.headers["content-type"], response.body) == ("image/png", b"")


def test_a_plain_http_request_goes_to_an_http_proxy_in_absolute_form_with_its_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, dialled = serve(
        monkeypatch, answer("HTTP/1.1 200 OK", {"Content-Type": "text/html"}, b"hi")
    )
    proxy = parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")
    request = Request("http://acme.example:8080/team", {}, None, 30)

    live_fetch(proxy)(request)
    server.thread.join()

    assert dialled == [("10.0.0.2", 3128)]
    assert server.head[0] == "GET http://acme.example:8080/team HTTP/1.1"
    assert "Host: acme.example:8080" in server.head
    assert "Proxy-Authorization: Basic dXNAZXI6cDpzcw==" in server.head


def test_an_https_request_tunnels_through_an_http_proxy_with_its_credentials() -> None:
    proxy = parse_proxy("http://us%40er:p%3Ass@10.0.0.2:3128")

    connection: Any = _connection(Request(TEAM, {}, None, 30), proxy)

    assert (connection.host, connection.port) == ("10.0.0.2", 3128)
    assert (connection._tunnel_host, connection._tunnel_port) == ("acme.example", 443)
    assert connection._tunnel_headers["Proxy-Authorization"] == "Basic dXNAZXI6cDpzcw=="


def test_a_socks5h_proxy_gets_the_host_name_to_resolve() -> None:
    proxy = parse_proxy("socks5h://10.0.0.2:9050")

    assert proxy == Proxy("socks5h", "10.0.0.2", 9050, None, None)
    connection: Any = _connection(Request(TEAM, {}, None, 30), proxy)
    assert (connection.host, connection.port) == ("acme.example", 443)


def test_a_direct_connection_without_checked_addresses_is_refused() -> None:
    with pytest.raises(Refused):
        _connection(Request(TEAM, {}, None, 30), None)


@pytest.mark.parametrize(
    "value",
    [
        "https://user:hunter2@proxy.example:443",
        "socks5://user:hunter2@proxy.example:1080",
        "user:hunter2@proxy.example",
        "http://user:hunter2@proxy.example:99999",
        "http://user:hunter2@proxy.example\n",
    ],
)
def test_a_proxy_the_wrapper_cant_use_is_refused_without_leaking_credentials(
    value: str, tmp_path: Path
) -> None:
    with pytest.raises(WrapperError) as raised:
        records_of(adapter_input(TEAM), tmp_path, ADAPTER_PROXY=value)

    assert "hunter2" not in str(raised.value)
    assert "proxy.example" not in str(raised.value)
