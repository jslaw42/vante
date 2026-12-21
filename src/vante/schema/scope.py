"""Collection scope: whether an adapter or lead is passive or active (ADR-0001, ADR-0033).

A lead and an adapter run are passive or active (`Scope`). An adapter's manifest can also say
`per-host` (`AdapterScope`): such an adapter is active on a URL whose host is a **subject
host** and passive on any other subject, so its scope is decided per subject (ADR-0033).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from vante.schema.entities import EntityType


class Scope(StrEnum):
    """Whether work only queries third-party sources or touches the subject's systems."""

    PASSIVE = "passive"
    ACTIVE = "active"


@dataclass(frozen=True, kw_only=True)
class SubjectHosts:
    """The project's subject hosts (ADR-0033): every Domain it holds as a fact or confirmed
    claim, with every host under it, and every IP it holds.

    Values are normalized keys, as the store holds them.
    """

    domains: frozenset[str] = frozenset()
    ips: frozenset[str] = frozenset()

    def covering(self, url: str) -> str | None:
        """The held Domain or IP that makes `url`'s host a subject host, or `None`.

        `url` is a normalized URL, so its host is lowercase ASCII or an IP literal.
        """
        host = urlsplit(url).hostname
        if host is None:
            return None
        if host in self.ips:
            return host
        labels = host.split(".")
        for start in range(len(labels)):
            candidate = ".".join(labels[start:])
            if candidate in self.domains:
                return candidate
        return None

    def values(self) -> tuple[str, ...]:
        """Every held Domain and IP, sorted, as an adapter run receives them (contract 1.2)."""
        return (*sorted(self.domains), *sorted(self.ips))


class AdapterScope(StrEnum):
    """An adapter's scope as its manifest declares it (ADR-0033)."""

    PASSIVE = "passive"
    ACTIVE = "active"
    PER_HOST = "per-host"
    """Active on a URL on a subject host, passive on any other subject."""

    def on(self, entity_type: EntityType, value: str, hosts: SubjectHosts) -> Scope:
        """This adapter's scope on the subject `entity_type`:`value` (a normalized value)."""
        match self:
            case AdapterScope.PASSIVE:
                return Scope.PASSIVE
            case AdapterScope.ACTIVE:
                return Scope.ACTIVE
            case AdapterScope.PER_HOST:
                if entity_type is EntityType.URL and hosts.covering(value) is not None:
                    return Scope.ACTIVE
                return Scope.PASSIVE

    @classmethod
    def widest(cls, scopes: Iterable["AdapterScope"]) -> "AdapterScope":
        """The widest of `scopes`: active, then per-host, then passive (also for none)."""
        found = set(scopes)
        for scope in (cls.ACTIVE, cls.PER_HOST):
            if scope in found:
                return scope
        return cls.PASSIVE
