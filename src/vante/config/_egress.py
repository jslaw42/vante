"""Egress profiles and which layer chooses among them (ADR-0021)."""

import re
from typing import Annotated

from pydantic import (
    AfterValidator,
    AnyUrl,
    Field,
    UrlConstraints,
    field_serializer,
    field_validator,
)

from vante.config._base import Section
from vante.config._layers import TRUSTED, Layer, SetBy

DIRECT = "direct"
"""The built-in egress profile: no proxy."""

ProxyUrl = Annotated[
    AnyUrl, UrlConstraints(allowed_schemes=["http", "https", "socks5h"], host_required=True)
]


class EgressProfile(Section):
    """A named route through a proxy, defined in the global config (ADR-0021)."""

    url: ProxyUrl = Field(repr=False)
    """The proxy, credentials included. Kept out of the repr so it doesn't end up in logs."""

    def llm_error(self, name: str) -> str | None:
        if self.url.scheme != "socks5h":
            return f"profile {name} uses {self.url.scheme}; LLM proxies require socks5h"
        return None

    @field_validator("url", mode="before")
    @classmethod
    def _refuse_socks5(cls, url: object) -> object:
        if isinstance(url, str) and url.lower().startswith("socks5://"):
            raise ValueError(
                "socks5:// would resolve names locally and leak them; use socks5h://, "
                "which has the proxy resolve them"
            )
        return url

    @field_serializer("url")
    def _without_credentials(self, url: AnyUrl) -> str:
        # Dumps may end up in logs or `vante config` output; the URL's userinfo is a secret.
        userinfo = "" if url.username is None and url.password is None else "***@"
        port = f":{url.port}" if url.port is not None else ""
        return f"{url.scheme}://{userinfo}{url.host}{port}{url.path or ''}".rstrip("/")


PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
"""How an egress profile is named: a lowercase slug, the same in a file and in `VANTE_*`."""


def _check_profile_names(profiles: dict[str, EgressProfile]) -> dict[str, EgressProfile]:
    if DIRECT in profiles:
        raise ValueError(f"{DIRECT} is built in and can't be defined")
    bad = [name for name in profiles if not PROFILE_NAME.fullmatch(name)]
    if bad:
        raise ValueError(
            f"profile names use lowercase letters, digits and hyphens: {', '.join(bad)}"
        )
    return profiles


class EgressSettings(Section):
    """Which egress adapter runs take, and the profiles to choose from (ADR-0021)."""

    profile: str = DIRECT
    """The egress profile adapter runs use: ``direct`` or a profile defined in the global config."""
    profiles: Annotated[
        dict[str, EgressProfile], AfterValidator(_check_profile_names), SetBy(TRUSTED)
    ] = Field(default={})
    adapters: Annotated[
        dict[str, str], SetBy(frozenset({Layer.PROJECT, Layer.ENVIRONMENT, Layer.COMMAND_LINE}))
    ] = Field(default={})
    """Per-adapter egress pins, set in the project config; a pin wins over `profile` (ADR-0021)."""
