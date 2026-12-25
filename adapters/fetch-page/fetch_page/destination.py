"""The destination check: which hosts and addresses the wrapper may send a request to."""

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from adapters.shared.contract import SubjectFailed

WEB_SCHEMES = frozenset({"http", "https"})
DEFAULT_PORTS = {"http": 80, "https": 443}
_DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
"""A host name label as vante takes it (`vante.schema.entities`), ASCII only."""
_NUMERIC_LABEL = re.compile(r"0x[0-9a-f]*|[0-9]+")
"""A label of a legacy IPv4 form such as `2130706433` or `0x7f.1`, which resolvers accept."""
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
_MAX_HOST_LENGTH = 253

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address

type Resolve = Callable[[str, int], Sequence[str]]
"""The addresses a host name resolves to, for a port. Raises `OSError`."""


class Refused(SubjectFailed):
    """The destination check refused a hop."""


@dataclass(frozen=True)
class SubjectHosts:
    """The project's subject hosts, as a passive run receives them (ADR-0033): normalized
    Domains, which cover every host under them, and IPs."""

    domains: frozenset[str]
    ips: frozenset[str]

    @classmethod
    def of(cls, values: Iterable[str]) -> "SubjectHosts":
        domains: set[str] = set()
        ips: set[str] = set()
        for value in values:
            text = value.strip().lower().removesuffix(".")
            try:
                ips.add(str(ipaddress.ip_address(text)))
            except ValueError:
                domains.add(text)
        return cls(frozenset(domains), frozenset(ips))

    def covering(self, host: str) -> str | None:
        """The subject host that `host` equals or falls under, or `None`. An IPv6 literal that
        carries an IPv4 address covers that address too, since it reaches the same server."""
        address = _ip_literal(host)
        if address is not None:
            for candidate in (address, _embedded_ipv4(address)):
                if candidate is not None and str(candidate) in self.ips:
                    return str(candidate)
            return None
        labels = host.split(".")
        for start in range(len(labels)):
            candidate = ".".join(labels[start:])
            if candidate in self.domains:
                return candidate
        return None


class Guard:
    """The destination check every hop passes before the wrapper sends anything."""

    def __init__(
        self, *, proxied: bool, subject_hosts: SubjectHosts | None, resolve: Resolve
    ) -> None:
        self._proxied = proxied
        self._subject_hosts = subject_hosts
        self._resolve = resolve

    def check(self, url: str) -> tuple[str, ...] | None:
        """Where a request for `url` may connect: the checked addresses under `direct`, `None`
        behind a proxy. Raises `Refused` for a destination the wrapper doesn't fetch."""
        parts = urlsplit(url)
        if parts.scheme not in WEB_SCHEMES:
            raise Refused(f"{url} isn't an http or https URL")
        host = checked_host(parts.hostname)
        if host is None:
            raise Refused(f"{url} has no host the wrapper can check")
        if self._subject_hosts is not None:
            covering = self._subject_hosts.covering(host)
            if covering is not None:
                raise Refused(f"{url} is on the subject host {covering}, and this run is passive")
        address = _ip_literal(host)
        if address is not None:
            _refuse_address(host, address)
            return None if self._proxied else (str(address),)
        if self._proxied:
            if host == "localhost" or host.endswith(".localhost"):
                raise Refused(f"{host} is the proxy's own host")
            return None
        return self._checked_addresses(host, _port(parts))

    def _checked_addresses(self, host: str, port: int) -> tuple[str, ...]:
        """Every address `host` resolves to, once none of them is forbidden."""
        try:
            found = tuple(dict.fromkeys(self._resolve(host, port)))
        except OSError:
            raise SubjectFailed(f"{host} doesn't resolve") from None
        if not found:
            raise SubjectFailed(f"{host} doesn't resolve")
        for text in found:
            try:
                resolved = ipaddress.ip_address(text)
            except ValueError:
                raise SubjectFailed(f"{host} resolved to something that isn't an address") from None
            _refuse_address(host, resolved)
        return found


def _refuse_address(host: str, address: Address) -> None:
    kind = forbidden_kind(address)
    if kind is not None:
        shown = host if host == str(address) else f"{host} ({address})"
        raise Refused(f"{shown} is a {kind} address")


def forbidden_kind(address: Address) -> str | None:
    """Why the wrapper never connects to `address`, or `None` for a global address.

    An IPv6 address that carries an IPv4 one (`_embedded_ipv4`) is judged by that address.
    """
    if address.is_loopback:
        return "loopback"
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        return forbidden_kind(embedded)
    if address.is_link_local:
        return "link-local"
    if address.is_multicast:
        return "multicast"
    if address.is_private:
        return "private"
    if not address.is_global:
        return "non-global"
    return None


def _embedded_ipv4(address: Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 one carries and reaches: IPv4-mapped, 6to4, NAT64 or the
    deprecated IPv4-compatible form (`::a.b.c.d`)."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    embedded = address.ipv4_mapped or address.sixtofour
    if embedded is None and (address in _NAT64 or address in _IPV4_COMPATIBLE):
        embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return embedded


def checked_host(hostname: str | None) -> str | None:
    """A URL's host as the wrapper checks it: lowercase, without a final dot, and either an IP
    literal or an ASCII host name. `None` for anything else, such as a non-ASCII name."""
    if hostname is None or hostname == "":
        return None
    host = hostname.lower().removesuffix(".")
    if ":" in host:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return None
        if isinstance(address, ipaddress.IPv6Address) and address.scope_id is not None:
            return None
        return str(address)
    if not host.isascii() or len(host) > _MAX_HOST_LENGTH:
        return None
    if not all(_DNS_LABEL.fullmatch(label) for label in host.split(".")):
        return None
    return host


def _ip_literal(host: str) -> Address | None:
    """`host` as an address when it is one, including legacy IPv4 forms a resolver accepts."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if all(_NUMERIC_LABEL.fullmatch(label) for label in host.split(".")):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def _port(parts: SplitResult) -> int:
    try:
        port = parts.port
    except ValueError:
        raise Refused("the URL has an invalid port") from None
    return port if port is not None else DEFAULT_PORTS[parts.scheme]


def url_host(url: str) -> str | None:
    try:
        return checked_host(urlsplit(url).hostname)
    except ValueError:
        return None
