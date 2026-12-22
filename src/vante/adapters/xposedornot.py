"""The native xposedornot adapter: the breaches an email address appears in (M6, Emails and IPs).

XposedOrNot answers without a key, at most 2 requests a second, 25 an hour and 100 a day from
one IP address. Runs keep to the first limit together. The other two are too long to wait out in
a run, so a run over them reports `rate_limited`.
"""

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, JsonValue

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.adapters.http import RateLimitedError, RequestPace, SourceClient, SourceError
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    IdEndpoint,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
    SubjectStatus,
    VanteId,
    normalize_breach,
)

BREACH_ANALYTICS = "https://api.xposedornot.com/v1/breach-analytics"
"""XposedOrNot's breaches of one email address, each described but without leaked records."""

PACE = RequestPace(2, period=1)
"""XposedOrNot's limit per second, which every xposedornot run in this process keeps to together."""

_ARTIFACT = "xposedornot.json"


def _encodable(text: str) -> str:
    text.encode()  # A lone surrogate raises a `ValueError`; the store couldn't save it.
    return text


type _Text = Annotated[str, AfterValidator(_encodable)]


class _Breach(BaseModel):
    """One breach, as much of it as the adapter reads."""

    name: _Text = Field(alias="breach")
    date: _Text | None = Field(default=None, alias="xposed_date")
    domain: _Text | None = None
    records: int | None = Field(default=None, alias="xposed_records")
    data: _Text | None = Field(default=None, alias="xposed_data")

    def attributes(self) -> dict[str, JsonValue]:
        """What the source says about the breach, without the fields it leaves empty or 0."""
        kinds: list[JsonValue] = [
            kind.strip() for kind in (self.data or "").split(";") if kind.strip()
        ]
        fields: dict[str, JsonValue] = {
            "date": self.date,
            "domain": self.domain,
            "records": self.records,
            "exposed_data": kinds,
        }
        return {name: value for name, value in fields.items() if bool(value)}


class _ExposedBreaches(BaseModel):
    # Not `JsonValue`, which refuses the whole list for one text that isn't valid Unicode.
    breaches: list[object] = Field(alias="breaches_details")


class _Answer(BaseModel):
    # Null, but never absent, for an address in no breach.
    exposed: _ExposedBreaches | None = Field(alias="ExposedBreaches")


class XposedOrNotAdapter:
    """Asks XposedOrNot which breaches each input Email appears in.

    Each becomes a Breach, under XposedOrNot's name for it, that the email is `exposed_in`. Its
    date (a year), domain, number of records and kinds of data are attributes. The source sends
    no leaked records. Every JSON answer goes into one artifact, the only place its summary of
    pastes is kept.

    An address in no breach gives nothing, which is a result. XposedOrNot answers the same for
    an address whose owner hides it, and doesn't mention breaches it considers sensitive. A
    subject it won't answer is reported failed or rate limited. One with a breach vante can't
    read is reported failed too, keeping the other breaches.
    """

    manifest = AdapterManifest(
        name="xposedornot",
        version=__version__,
        accepts=frozenset({EntityType.EMAIL}),
        produces=frozenset({EntityType.BREACH}),
        scope=AdapterScope.PASSIVE,
        # One subject a run bounds its waits: 4 attempts of 30 s, with at most 90 s between them
        # (`vante.adapters.http`).
        batch=False,
        timeout=timedelta(minutes=5),
        proxy=True,
        required_keys=frozenset(),
        terms=(
            "Non-commercial use only without a paid licence. "
            "Credit XposedOrNot (xposedornot.com) as the source."
        ),
    )

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        lookup = _Lookup(SourceClient(context.http, pace=PACE))
        for subject in context.inputs:
            status = await lookup.run(subject.id, subject.value)
            if status is not None:
                yield SubjectOutcomeRecord(subject=subject.id, status=status)
        for record in lookup.records():
            yield record
        if lookup.captured:
            yield _write_artifact(context.artifact_dir, lookup.captured)


class _Lookup:
    """The breaches a run finds, and every answer it read."""

    def __init__(self, source: SourceClient) -> None:
        self._source = source
        self._breaches: dict[str, EntityRecord] = {}
        self._relations: list[RelationRecord] = []
        self._blocked = False
        self.captured: list[dict[str, JsonValue]] = []

    async def run(self, email: VanteId, address: str) -> SubjectStatus | None:
        """Look up the breaches of `address`: the subject's outcome, if not ok."""
        try:
            found = await self._read(address)
        except SourceError as error:
            return error.status
        except ValueError:
            return "failed"
        return self._record(email, found)

    def records(self) -> list[ContractRecord]:
        return [*self._breaches.values(), *self._relations]

    async def _read(self, address: str) -> list[object]:
        """The address's breaches; the answer goes into the artifact.

        Raises `SourceError` when XposedOrNot won't answer, and `ValueError` for an answer that
        doesn't say whether there are breaches.
        """
        if self._blocked:
            raise RateLimitedError("not sent, XposedOrNot blocks this client")
        reply = await self._source.send(
            "GET", BREACH_ANALYTICS, params={"email": address}, timeout=30
        )
        if reply.status_code == 403:
            # For a day, XposedOrNot blocks any client that keeps going over its limits.
            self._blocked = True
            raise RateLimitedError(f"GET {BREACH_ANALYTICS} answered 403")
        if not reply.is_success:
            raise SourceError(f"GET {BREACH_ANALYTICS} answered {reply.status_code}")
        body = reply.json()
        self.captured.append({"email": address, "url": BREACH_ANALYTICS, "response": body})
        exposed = _Answer.model_validate(body).exposed
        return [] if exposed is None else exposed.breaches

    def _record(self, email: VanteId, found: list[object]) -> SubjectStatus | None:
        """Record each breach once, though XposedOrNot can list one twice: `failed` if vante
        can't read one."""
        status: SubjectStatus | None = None
        exposed_in: dict[str, EntityRecord] = {}
        for raw in found:
            try:
                breach = _Breach.model_validate(raw)
                key = normalize_breach(breach.name)
            except ValueError:
                status = "failed"
                continue
            exposed_in[key] = self._breaches.setdefault(
                key,
                EntityRecord(
                    ref=f"breach{len(self._breaches) + 1}",
                    type=EntityType.BREACH,
                    value=breach.name,
                    attributes=breach.attributes(),
                ),
            )
        self._relations += [
            RelationRecord(
                type=RelationType.EXPOSED_IN,
                source=IdEndpoint(id=email),
                target=RefEndpoint(ref=entity.ref),
            )
            for entity in exposed_in.values()
        ]
        return status


def _write_artifact(artifact_dir: Path, captured: list[dict[str, JsonValue]]) -> ArtifactRecord:
    text = json.dumps(captured, indent=2, ensure_ascii=False) + "\n"
    # A lone surrogate, which JSON can carry but UTF-8 can't, goes back to its JSON escape.
    content = text.encode(errors="backslashreplace")
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        path=_ARTIFACT, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
    )
