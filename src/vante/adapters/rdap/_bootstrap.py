"""IANA's bootstrap files (RFC 9224): which RDAP server to ask, cached between runs."""

import ipaddress
import os
import tempfile
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx2
from pydantic import AwareDatetime, BaseModel, ValidationError

from vante.adapters.http import SourceClient, SourceError
from vante.adapters.rdap._requests import REQUEST_TIMEOUT

type BootstrapKind = Literal["dns", "ipv4", "ipv6"]

BOOTSTRAP_URL = "https://data.iana.org/rdap/"
"""Where IANA publishes the RDAP bootstrap files (RFC 9224): `dns.json`, `ipv4.json` and
`ipv6.json` name the authoritative RDAP servers for each top-level domain and address block."""

FRESH_FOR = timedelta(hours=24)
"""How long a cached bootstrap file is used without asking IANA whether it changed."""


def _now() -> datetime:
    # The one place the run reads the wall clock, for bootstrap freshness; tests replace it.
    return datetime.now(UTC)


class _BootstrapFile(BaseModel):
    """What vante reads from an IANA bootstrap file: its services, each a list of entries
    (top-level domains or CIDR blocks) and the base URLs of the servers for them."""

    services: list[tuple[list[str], list[str]]]


class _CachedBootstrap(_BootstrapFile):
    """A bootstrap file in the cache, with what it takes to revalidate it."""

    etag: str | None = None
    last_modified: str | None = None
    checked_at: AwareDatetime
    """When IANA last confirmed or sent it."""


@dataclass(frozen=True)
class Bootstrap:
    """One bootstrap file's servers, by the `https` base URL each entry names first."""

    services: list[tuple[list[str], list[str]]]

    @property
    def hosts(self) -> frozenset[str]:
        """The hosts of every `https` server the file names: where a redirect may go."""
        return frozenset(
            host
            for _, urls in self.services
            for url in urls
            if url.startswith("https://") and (host := urlsplit(url).hostname) is not None
        )

    def server_for_domain(self, domain: str) -> str | None:
        """The base URL for `domain`: the entry matching most of its trailing labels."""
        servers = {entry.lower(): urls for entries, urls in self.services for entry in entries}
        labels = domain.split(".")
        for start in range(len(labels)):
            urls = servers.get(".".join(labels[start:]))
            if urls is not None:
                return _https(urls)
        return None

    def server_for_ip(self, address: str) -> str | None:
        """The base URL for `address`: the entry with the longest prefix that holds it."""
        ip = ipaddress.ip_address(address)
        best: tuple[int, list[str]] | None = None
        for entries, urls in self.services:
            for entry in entries:
                try:
                    network = ipaddress.ip_network(entry)
                except ValueError:
                    continue
                if ip in network and (best is None or network.prefixlen > best[0]):
                    best = (network.prefixlen, urls)
        return None if best is None else _https(best[1])


def _https(urls: Iterable[str]) -> str | None:
    """The first `https` base URL, ending in `/`; plain `http` is never used."""
    for url in urls:
        if url.startswith("https://"):
            return url if url.endswith("/") else f"{url}/"
    return None


class Bootstraps:
    """One run's bootstrap files, read from the cache or IANA once each."""

    def __init__(self, source: SourceClient, cache_dir: Path) -> None:
        self._source = source
        self._cache_dir = cache_dir
        self._files: dict[BootstrapKind, Bootstrap | SourceError] = {}

    async def get(self, kind: BootstrapKind) -> Bootstrap:
        """The bootstrap file `kind`; raises `SourceError` when there is neither a cached
        copy nor one from IANA. A failure is remembered for the rest of the run."""
        found = self._files.get(kind)
        if found is None:
            try:
                found = Bootstrap(await self._fetch(kind))
            except SourceError as error:
                found = error
            self._files[kind] = found
        if isinstance(found, SourceError):
            raise found
        return found

    async def _fetch(self, kind: BootstrapKind) -> list[tuple[list[str], list[str]]]:
        path = self._cache_dir / f"{kind}.json"
        cached = _read_cache(path)
        now = _now()
        if cached is not None and now - cached.checked_at < FRESH_FOR:
            return cached.services
        headers: dict[str, str] = {}
        if cached is not None and cached.etag is not None:
            headers["If-None-Match"] = cached.etag
        if cached is not None and cached.last_modified is not None:
            headers["If-Modified-Since"] = cached.last_modified
        url = f"{BOOTSTRAP_URL}{kind}.json"
        try:
            response = await self._source.send(
                "GET", url, headers=headers, timeout=REQUEST_TIMEOUT, follow_redirects=False
            )
            fresh = _revalidated(cached, response, now)
        except SourceError:
            if cached is None:
                raise
            return cached.services  # a stale copy beats no lookup at all
        _write_cache(path, fresh)
        return fresh.services


def _revalidated(
    cached: _CachedBootstrap | None, response: httpx2.Response, now: datetime
) -> _CachedBootstrap:
    """The cache entry IANA's `response` leaves; raises `SourceError` for an unusable one."""
    if response.status_code == 304 and cached is not None:
        return cached.model_copy(update={"checked_at": now})
    if not response.is_success:
        raise SourceError(f"GET {response.request.url} answered {response.status_code}")
    try:
        file = _BootstrapFile.model_validate_json(response.content)
    except ValidationError:
        raise SourceError(f"GET {response.request.url} answered no bootstrap file") from None
    return _CachedBootstrap(
        services=file.services,
        etag=response.headers.get("etag"),
        last_modified=response.headers.get("last-modified"),
        checked_at=now,
    )


def _read_cache(path: Path) -> _CachedBootstrap | None:
    """The cached bootstrap file at `path`, or `None` when it is missing or unreadable."""
    try:
        return _CachedBootstrap.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None


def _write_cache(path: Path, entry: _CachedBootstrap) -> None:
    """Replace the cache entry atomically. A cache that can't be written costs a request next
    time, nothing more."""
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(entry.model_dump_json().encode())
            Path(temporary).replace(path)
        except OSError:
            Path(temporary).unlink(missing_ok=True)
            raise
