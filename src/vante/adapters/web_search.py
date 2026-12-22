"""The native web-search adapter: the analyst's SearXNG instance, through its JSON API."""

import hashlib
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import timedelta

import httpx2
from pydantic import BaseModel, JsonValue, ValidationError

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterRunError, InputEntity, RunContext
from vante.adapters.http import SourceClient, SourceError
from vante.config import DIRECT, Config, is_loopback_host
from vante.egress import resolve_egress
from vante.schema import (
    AdapterScope,
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    SubjectOutcomeRecord,
    SubjectStatus,
)

NAME = "web-search"

NO_SEARCH_INSTANCE = (
    f"{NAME} needs a search instance; set [search] url in the global config or VANTE_SEARCH__URL"
)

REQUEST_TIMEOUT = 15.0
"""Seconds one search may take. SearXNG gives up on slow engines well before this."""

_RATE_LIMITED_ENGINE = ("too many requests", "captcha")
"""How SearXNG words an engine's `unresponsive_engines` reason when the engine throttled it."""


@dataclass(frozen=True, kw_only=True)
class WebSearchOptions:
    """What one run of web-search needs: where to search and how many results to keep."""

    endpoint: str | None = field(repr=False)
    """The instance's `/search` URL, credentials included, or `None` without an instance."""
    results: int

    @classmethod
    def from_config(cls, config: Config) -> "WebSearchOptions":
        results = config.web_search.results
        if config.search.url is None:
            return cls(endpoint=None, results=results)
        url = httpx2.URL(str(config.search.url))
        path = url.path.rstrip("/")
        if not path.endswith("/search"):
            path += "/search"
        return cls(endpoint=str(url.copy_with(path=path, fragment=None)), results=results)


def search_refusal(config: Config) -> str | None:
    """Why web-search can't run under `config`, or `None` when it can.

    It needs a search instance, and one on the loopback is reachable only without a proxy:
    through a proxy, `localhost` would mean the proxy's host (M5, "Web").
    """
    url = config.search.url
    if url is None:
        return NO_SEARCH_INSTANCE
    egress = resolve_egress(config, NAME)
    if egress.proxy is not None and is_loopback_host(url.host or ""):
        return (
            f"{NAME} can't reach a search instance on the loopback through egress profile "
            f'{egress.profile}; pin it to {DIRECT}: [egress.adapters] {NAME} = "{DIRECT}"'
        )
    return None


class _Answer(BaseModel):
    """The part of a SearXNG JSON answer vante reads; the artifact keeps all of it."""

    results: list[JsonValue]
    unresponsive_engines: list[JsonValue] = []
    """``[engine, reason]`` pairs for the engines that didn't answer SearXNG."""

    def unanswered(self) -> SubjectStatus | None:
        """The outcome of a search with no results because engines didn't answer, if it was.

        No results then says nothing about the subject, so the subject isn't completed.
        """
        if self.results or not self.unresponsive_engines:
            return None
        reasons = str(self.unresponsive_engines).lower()
        throttled = any(reason in reasons for reason in _RATE_LIMITED_ENGINE)
        return "rate_limited" if throttled else "failed"


class _Result(BaseModel):
    url: str
    title: str | None = None
    content: str | None = None
    engines: list[str] = []


class WebSearchAdapter:
    """Searches the web for each subject's value through the analyst's SearXNG instance.

    Each subject is one GET to the instance's JSON API, sent through a `SourceClient` over the
    run's client, so it follows the adapter's egress profile and backs off on rate limits.
    The value is searched as an exact phrase. The first `results` usable search results become
    URL entities with their title, snippet, engines and rank, the result's 1-based position in
    SearXNG's answer. A result is evidence for its URL alone: it doesn't establish any link to
    the subject, so the adapter records no relation. Each answer is kept whole as an artifact.
    A subject whose search fails or stays rate limited, at SearXNG or at every engine that
    would have answered, gets that outcome, and the others go on.
    """

    manifest = AdapterManifest(
        name=NAME,
        version=__version__,
        accepts=frozenset({EntityType.EMAIL, EntityType.USERNAME, EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.URL}),
        scope=AdapterScope.PASSIVE,
        batch=True,
        timeout=timedelta(minutes=30),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[WebSearchOptions]) -> AsyncIterator[ContractRecord]:
        if context.settings.endpoint is None:
            raise AdapterRunError(NO_SEARCH_INSTANCE)
        endpoint = httpx2.URL(context.settings.endpoint)
        yield self.manifest.header()
        source = SourceClient(context.http)
        for subject in context.inputs:
            url = endpoint.copy_merge_params({"q": _phrase(subject.value), "format": "json"})
            try:
                response = await source.send("GET", str(url), timeout=REQUEST_TIMEOUT)
            except SourceError as error:
                yield error.outcome(subject.id)
                continue
            if not response.is_success:  # 403 when the instance has the JSON format turned off
                yield SubjectOutcomeRecord(subject=subject.id, status="failed")
                continue
            try:
                answer = _Answer.model_validate_json(response.content)
            except ValidationError:
                yield SubjectOutcomeRecord(subject=subject.id, status="failed")
                continue
            for record in _results(subject, answer.results, context.settings.results):
                yield record
            if (status := answer.unanswered()) is not None:
                yield SubjectOutcomeRecord(subject=subject.id, status=status)
            path = f"search-{subject.id}.json"
            (context.artifact_dir / path).write_bytes(response.content)
            yield ArtifactRecord(
                path=path,
                sha256=hashlib.sha256(response.content).hexdigest(),
                media_type="application/json",
            )


def _phrase(value: str) -> str:
    """`value` as an exact-phrase query. The leading quote also keeps SearXNG from reading
    a value such as ``!wp`` or ``:de`` as an engine or language prefix."""
    return '"' + " ".join(value.replace('"', " ").split()) + '"'


def _results(subject: InputEntity, results: list[JsonValue], limit: int) -> Iterator[EntityRecord]:
    """The first `limit` usable search results as URL entities. A result without a valid URL
    is skipped but keeps its place in the ranking, so a rank is always SearXNG's own."""
    kept = 0
    for rank, item in enumerate(results, 1):
        if kept == limit:
            return
        try:
            result = _Result.model_validate(item)
            texts = {"title": result.title or "", "snippet": result.content or ""}
            attributes: dict[str, JsonValue] = {key: text for key, text in texts.items() if text}
            record = EntityRecord(
                ref=f"url-{subject.id}-{rank}",
                type=EntityType.URL,
                value=result.url,
                attributes=attributes | {"engines": [*result.engines], "rank": rank},
            )
        except ValidationError:
            continue
        kept += 1
        yield record
