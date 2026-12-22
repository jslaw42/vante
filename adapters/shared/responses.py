"""HTTP responses as the page wrappers read them, live or replayed from a recording."""

import json
import ssl
import subprocess
import zlib
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from adapters.shared.contract import SubjectFailed, WrapperError, sha256
from adapters.shared.proxy import ProxyError

MAX_BODY_BYTES = 5 * 1024 * 1024
"""The most of a response, and of a decompressed page, a wrapper reads."""
MAX_REDIRECTS = 5
LIMIT_STATUSES = frozenset({429, *range(500, 600)})
"""Answers that ask the client to slow down. When they persist, the subject is rate limited."""
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class Response:
    """An HTTP response, its body cut off after `MAX_BODY_BYTES + 1` bytes."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    """Header names in lowercase."""
    body: bytes = b""


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The wait `Retry-After` asks for, in seconds, or `None` without a usable one.

    An HTTP date counts from the answer's `Date`, so a skewed local clock doesn't matter.
    """
    value = headers.get("retry-after", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        until = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        now = parsedate_to_datetime(headers.get("date", ""))
    except (TypeError, ValueError, OverflowError):
        now = datetime.now(UTC)
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return max(0.0, (until - now).total_seconds())


def describe(error: BaseException) -> str:
    """What went wrong with a request, for a note."""
    # Never the error's arguments: a proxy error could carry the proxy's address.
    if isinstance(error, TimeoutError):
        return "the request timed out"
    if isinstance(error, ProxyError):
        return str(error)
    if isinstance(error, ssl.SSLError):
        return "TLS failed"
    return f"network error ({type(error).__name__})"


def media_type_of(content_type: str) -> str:
    """The media type in a `Content-Type`, without its parameters."""
    return content_type.partition(";")[0].strip().lower()


def decode(response: Response, what: str) -> bytes:
    """The body without its content encoding, at most `MAX_BODY_BYTES`. `what` names it."""
    if len(response.body) > MAX_BODY_BYTES:
        raise SubjectFailed(f"{what} is larger than {MAX_BODY_BYTES} bytes")
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding in {"", "identity"}:
        return response.body
    if encoding in {"gzip", "x-gzip"}:
        wbits = 16 + zlib.MAX_WBITS
    elif encoding == "deflate":
        wbits = zlib.MAX_WBITS
    else:
        raise SubjectFailed(f"{what} has an unsupported content encoding {encoding!r}")
    decompressor = zlib.decompressobj(wbits)
    try:
        page = decompressor.decompress(response.body, MAX_BODY_BYTES + 1)
    except zlib.error:
        raise SubjectFailed(f"{what} isn't valid {encoding}") from None
    if len(page) > MAX_BODY_BYTES:
        raise SubjectFailed(f"{what} is larger than {MAX_BODY_BYTES} bytes decompressed")
    return page


@dataclass(frozen=True)
class Replay:
    """Recorded HTTP exchanges, host addresses and trafilatura output, from `ADAPTER_REPLAY`.

    The file is JSON, `{"addresses": {host: [address]}, "trafilatura": {sha256: filename},
    "exchanges": [{"url", "status", "headers", "body"}]}`; `addresses` may be left out. `body`
    names a file next to it holding the recorded body as it came over the wire, and trafilatura's
    output is found by the SHA-256 of the decoded page. A URL recorded more than once gets its
    answers in order. Anything asked for with no recorded answer left fails the run, so a replay
    can't silently drift from what the wrapper asks.
    """

    answers: Mapping[str, deque[Response]]
    addresses: Mapping[str, list[str]]
    outputs: Mapping[str, bytes]

    @classmethod
    def read(cls, path: Path) -> "Replay":
        try:
            recorded = json.loads(path.read_text())
            addresses = {
                host: [str(address) for address in found]
                for host, found in recorded.get("addresses", {}).items()
            }
            outputs = {
                digest: (path.parent / filename).read_bytes()
                for digest, filename in recorded["trafilatura"].items()
            }
            answers: dict[str, deque[Response]] = {}
            for exchange in recorded["exchanges"]:
                body = b""
                if exchange.get("body"):
                    body = (path.parent / exchange["body"]).read_bytes()
                headers = {
                    name.lower(): value for name, value in exchange.get("headers", {}).items()
                }
                response = Response(int(exchange["status"]), headers, body)
                answers.setdefault(exchange["url"], deque()).append(response)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise WrapperError(f"could not read ADAPTER_REPLAY {str(path)!r}: {error}") from None
        return cls(answers, addresses, outputs)

    def answer(self, url: str) -> Response:
        """The next recorded answer for `url`."""
        queue = self.answers.get(url)
        if queue is None or len(queue) == 0:
            raise WrapperError(f"ADAPTER_REPLAY has no recorded answer for {url}")
        return queue.popleft()

    def resolve(self, host: str, port: int) -> list[str]:
        """The recorded addresses of `host`."""
        del port
        if host not in self.addresses:
            raise WrapperError(f"ADAPTER_REPLAY has no recorded addresses for {host}")
        return self.addresses[host]

    def trafilatura(
        self, argv: Sequence[str], page: bytes, timeout: float
    ) -> subprocess.CompletedProcess[bytes]:
        """trafilatura's recorded output for `page`."""
        del timeout
        try:
            output = self.outputs[sha256(page)]
        except KeyError:
            raise WrapperError("no recorded trafilatura output for this page") from None
        return subprocess.CompletedProcess(argv, 0, stdout=output)
