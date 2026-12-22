"""LLM providers: their names, endpoints and settings (ADR-0028)."""

import ipaddress
import re
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, SecretStr, model_validator

from vante.config._base import Section

KEYRING_SERVICE = "vante"
"""The OS keychain service name vante stores provider and adapter keys under."""

PROVIDER_ALIAS = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
"""How a provider is named: a lowercase ASCII letter, then lowercase letters and digits with
single underscores between segments. ``VANTE_*`` reads a double underscore as nesting."""

ProviderAlias = Annotated[str, Field(pattern=f"^{PROVIDER_ALIAS.pattern}$")]


def define_provider_advice(alias: str) -> str:
    """How the analyst defines the provider `alias`, wherever a setting names it and no
    provider has it."""
    return (
        f"define [providers.{alias}] in the global config or set "
        f"VANTE_PROVIDERS__{alias.upper()}__BASE_URL"
    )


def normalize_base_url(url: str) -> str:
    """`url` as one endpoint is spelled everywhere: scheme and host lowercase, the scheme's
    default port dropped, trailing slashes removed. Refuses anything but an absolute HTTP(S)
    URL with a host, an optional port and a path. Never echoes `url`, which may hold
    credentials."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise ValueError("must be an absolute http:// or https:// URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or parts.hostname is None or not parts.hostname:
        raise ValueError("must be an absolute http:// or https:// URL with a host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            "must not carry credentials; give the provider's key as api_key, in "
            "VANTE_PROVIDERS__<NAME>__API_KEY or in the OS keychain"
        )
    if parts.query or url.rstrip("/").endswith("?"):
        raise ValueError("must not have a query string")
    if parts.fragment or "#" in url:
        raise ValueError("must not have a fragment")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if scheme == "https" else 80
    netloc = host if port is None or port == default_port else f"{host}:{port}"
    return f"{scheme}://{netloc}{parts.path.rstrip('/')}"


def is_loopback_host(host: str) -> bool:
    """Whether `host` is ``localhost`` or a literal loopback address; a private address isn't."""
    host = host.removeprefix("[").removesuffix("]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_loopback_url(base_url: str) -> bool:
    """Whether the normalized `base_url` points at ``localhost`` or a literal loopback
    address: reached directly, never through a proxy, and allowed plain HTTP."""
    return is_loopback_host(urlsplit(base_url).hostname or "")


def is_plain_http_off_loopback(base_url: str) -> bool:
    """Whether the normalized `base_url` sends plain HTTP off this machine, which a provider
    may do only with ``allow_insecure``."""
    return not base_url.startswith("https://") and not is_loopback_url(base_url)


def non_empty_secret(value: SecretStr) -> SecretStr:
    if not value.get_secret_value().strip():
        raise ValueError("must not be empty")
    return value


ProviderKey = Annotated[SecretStr, AfterValidator(non_empty_secret)] | None


class ProviderSettings(Section):
    """A provider: one OpenAI Chat Completions compatible endpoint, defined only in the global
    config or ``VANTE_*`` (ADR-0014)."""

    base_url: Annotated[str, AfterValidator(normalize_base_url)]
    """The API base including its full prefix (``https://openrouter.ai/api/v1``), normalized.
    vante appends only protocol resource paths such as ``/chat/completions``."""
    auth: bool = True
    """Whether requests carry ``Authorization: Bearer <key>``; `False` sends no such header."""
    api_key: ProviderKey = Field(default=None, repr=False)
    streaming: bool = True
    allow_insecure: bool = False
    """Whether plain ``http://`` may reach a host other than the loopback."""

    @property
    def is_loopback(self) -> bool:
        """Whether the endpoint is ``localhost`` or a literal loopback address: reached
        directly, never through a proxy, and allowed plain HTTP."""
        return is_loopback_url(self.base_url)

    @property
    def is_https(self) -> bool:
        return self.base_url.startswith("https://")

    @model_validator(mode="after")
    def _check(self) -> "ProviderSettings":
        if not self.auth and self.api_key is not None:
            raise ValueError("api_key: a provider with auth = false takes no key; remove it")
        if is_plain_http_off_loopback(self.base_url) and not self.allow_insecure:
            raise ValueError(
                "base_url: plain http:// is allowed only to localhost or a loopback address; "
                "use https://, or set allow_insecure = true to send this provider's traffic "
                "unencrypted"
            )
        return self
