"""The sections of single adapters."""

from typing import Annotated

from pydantic import (
    AfterValidator,
    Field,
    HttpUrl,
    NonNegativeInt,
    PositiveInt,
    UrlConstraints,
    field_validator,
)

from vante.config._base import Section
from vante.config._layers import UNTRUSTED, CheckedIn
from vante.config._providers import is_loopback_host


class CompaniesHouseSettings(Section):
    """How many UK companies to look up per organization name, and officers per person's."""

    max_matches: int = Field(default=5, ge=1, le=100)
    """How many of the search's top matches it reads profiles and officers for; the API
    returns at most 100 per search page."""
    max_people: int = Field(default=10, ge=1, le=100)
    """How many of the officer search's top matches it reads appointments for."""


class CrtshSettings(Section):
    """What the crtsh adapter downloads from crt.sh."""

    max_certificates: NonNegativeInt = 20
    """How many of a domain's newest certificates it downloads and records; 0 records names only."""


QUAD9_DOH = "https://dns.quad9.net/dns-query"

HttpsUrl = Annotated[HttpUrl, UrlConstraints(allowed_schemes=["https"])]


def _refuse_credentials(url: HttpUrl) -> HttpUrl:
    # A URL is the one place a secret could hide inside an allowed key (ADR-0014).
    if url.username is not None or url.password is not None:
        raise ValueError("a URL outside the global config can't carry credentials")
    return url


class DnsSettings(Section):
    """How vante resolves names: DNS-over-HTTPS through a single resolver."""

    resolver: Annotated[HttpsUrl, CheckedIn(UNTRUSTED, AfterValidator(_refuse_credentials))] = (
        HttpUrl(QUAD9_DOH)
    )


class GleifSettings(Section):
    """What the gleif adapter keeps of a search for an Organization's name."""

    max_matches: Annotated[PositiveInt, Field(le=20)] = 5
    """How many of the best-matching LEI records it keeps, at most 20 to bound a run."""


class RechercheEntreprisesSettings(Section):
    """How many French companies to keep per organization name, and officers per person's."""

    max_matches: int = Field(default=5, ge=1, le=25)
    """How many of the search's top matches it records; the API returns at most 25 a page."""
    max_people: int = Field(default=10, ge=1, le=25)
    """How many officers with a person's name it records, and how many companies it reads for
    each split of the name; the API returns at most 25 a page."""


class MaigretSettings(Section):
    """What the maigret adapter searches a username on."""

    top_sites: PositiveInt = 500
    """How many of the top-ranked sites in maigret's database it checks."""


class SearchSettings(Section):
    """The analyst's search instance, which the web-search adapter queries.

    Set only in the global config or by ``VANTE_*`` variables, because its URL can carry
    credentials, like a proxy URL (ADR-0014, ADR-0021).
    """

    url: HttpUrl | None = Field(default=None, repr=False, exclude=True)
    """The SearXNG instance, credentials included. Without it, web-search can't run."""

    @field_validator("url")
    @classmethod
    def _refuse_plain_credentials(cls, url: HttpUrl | None) -> HttpUrl | None:
        if url is None or url.scheme == "https" or is_loopback_host(url.host or ""):
            return url
        if url.username is not None or url.password is not None:
            raise ValueError(
                "a search instance off the loopback must use https:// "
                "to carry a user name or password"
            )
        return url


class WebSearchSettings(Section):
    """What the web-search adapter keeps of each search."""

    results: PositiveInt = 10
    """How many search results it keeps per subject. It reads one page of SearXNG's answer,
    so a larger number keeps no more than that page holds."""


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)
"""A current desktop browser's User-Agent, which fetch-page sends unless configured otherwise.
The only copy: the wrapper has no default and takes what vante sends it."""


class FetchPageSettings(Section):
    """How the fetch-page adapter presents itself to the pages it fetches."""

    user_agent: str = Field(
        default=DEFAULT_USER_AGENT, min_length=1, max_length=512, pattern=r"^[ -~]+$"
    )
    """The `User-Agent` header, recorded in each fetch's evidence. Printable ASCII only."""

    @field_validator("user_agent")
    @classmethod
    def _no_padding(cls, value: str) -> str:
        if value.strip() != value:
            raise ValueError("must not start or end with a space")
        return value
