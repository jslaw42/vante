"""The built-in native adapters, by name, and where each one's settings come from."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from vante.adapters.base import Adapter
from vante.adapters.dns import DnsAdapter
from vante.config import Config, DnsSettings


@dataclass(frozen=True, kw_only=True)
class NativeAdapter[S]:
    """A built-in native adapter and how the runner sets up a run of it.

    `S` is the adapter's settings type. `settings` picks them out of the
    effective config, and `endpoint` names the API a run with those settings
    queries, which goes into the adapter run's evidence (ingest redacts it).
    """

    adapter: Adapter[S]
    settings: Callable[[Config], S]
    endpoint: Callable[[S], str | None]


def _dns_settings(config: Config) -> DnsSettings:
    return config.dns


def _dns_endpoint(settings: DnsSettings) -> str:
    return str(settings.resolver)


NATIVE_ADAPTERS: Mapping[str, NativeAdapter[Any]] = {
    "dns": NativeAdapter(adapter=DnsAdapter(), settings=_dns_settings, endpoint=_dns_endpoint),
}
"""Every built-in native adapter, keyed by its manifest name."""
