"""Requests to the Internet Archive: HTTPS only, one at a time, slowing down when it asks."""

import http.client
import ssl
from collections.abc import Callable
from typing import override
from urllib.parse import urlsplit

from adapters.shared.budget import Budget
from adapters.shared.contract import SubjectFailed, WrapperError
from adapters.shared.proxy import Proxy, socks_connection, tunnel_connection
from adapters.shared.responses import (
    LIMIT_STATUSES,
    MAX_BODY_BYTES,
    Response,
    describe,
    retry_after,
)
from archive_page import note

USER_AGENT = "vante-archive-page (+https://github.com/jslaw42/vante)"
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 4
"""Tries per request: the first and three retries."""
BACKOFF_SECONDS = (5.0, 10.0, 20.0)
"""Waits before each retry when the answer gives no usable `Retry-After`."""
MAX_RETRY_AFTER_SECONDS = 120.0
"""A longer `Retry-After` is a persistent limit: the wrapper stops instead of waiting."""

type Fetch = Callable[[str, float], Response]
"""GETs a URL with a timeout (seconds). Raises `OSError` or `http.client.HTTPException`."""


class RateLimited(Exception):
    """The Internet Archive kept limiting requests."""


class Client:
    """GETs one URL at a time, retrying limits, 5xx answers and network errors with backoff."""

    def __init__(self, fetch: Fetch, budget: Budget) -> None:
        self._fetch = fetch
        self._budget = budget

    def remaining(self) -> float:
        return self._budget.remaining()

    def get(self, url: str) -> Response:
        """The first answer that isn't a limit, a 5xx or a network error.

        Raises `RateLimited` when the last try was a 429 or 5xx, and `SubjectFailed` when it was
        a network error, or when the run's time budget runs out.
        """
        problem: str | None = None
        limited = False
        for attempt in range(MAX_ATTEMPTS):
            remaining = self.remaining()
            if remaining <= 0:
                after = "" if problem is None else f" after {problem}"
                raise SubjectFailed(f"the run's time budget ran out{after}")
            wait: float | None = None
            try:
                response = self._fetch(url, min(REQUEST_TIMEOUT_SECONDS, remaining))
            except (OSError, http.client.HTTPException) as error:
                problem, limited = describe(error), False
            else:
                if response.status not in LIMIT_STATUSES:
                    return response
                problem = f"HTTP {response.status}"
                limited = True
                wait = retry_after(response.headers)
            if attempt + 1 == MAX_ATTEMPTS:
                break
            delay = BACKOFF_SECONDS[attempt] if wait is None else wait
            if delay > MAX_RETRY_AFTER_SECONDS or delay >= self.remaining():
                break
            note(f"{problem} from {urlsplit(url).hostname}; retrying in {delay:g}s")
            self._budget.sleep(delay)
        if limited:
            raise RateLimited(problem)
        raise SubjectFailed(problem or "no answer")


def live_fetch(proxy: Proxy | None) -> Fetch:
    """A `Fetch` over the network, through `proxy` when given. HTTPS only."""

    def fetch(url: str, timeout: float) -> Response:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname is None or parts.hostname == "":
            raise WrapperError(f"refusing to fetch a non-HTTPS URL: {url}")
        connection = _connection(parts.hostname, parts.port or 443, proxy, timeout)
        target = parts.path or "/"
        if parts.query:
            target += f"?{parts.query}"
        try:
            connection.request(
                "GET",
                target,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Encoding": "gzip",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            body = response.read(MAX_BODY_BYTES + 1)
            headers = {name.lower(): value for name, value in response.getheaders()}
            return Response(response.status, headers, body)
        finally:
            connection.close()

    return fetch


def _connection(
    host: str, port: int, proxy: Proxy | None, timeout: float
) -> http.client.HTTPSConnection:
    context = ssl.create_default_context()
    if proxy is None:
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    if proxy.scheme == "socks5h":
        return _SocksHTTPSConnection(host, port, proxy=proxy, timeout=timeout, context=context)
    return tunnel_connection(proxy, host, port, timeout=timeout, tls=context)


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS through a SOCKS5 proxy that resolves the host name itself (`socks5h`)."""

    def __init__(
        self, host: str, port: int, *, proxy: Proxy, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._proxy = proxy
        self._open_timeout = timeout
        self._tls = context

    @override
    def connect(self) -> None:
        sock = socks_connection(self._proxy, self.host, self.port, self._open_timeout)
        try:
            self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
