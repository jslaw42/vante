"""The native recherche-entreprises adapter: French companies by name (M6, Registries).

The French government's company search needs no key and allows 7 requests a second from one IP
address.
"""

import hashlib
import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from datetime import timedelta
from itertools import count
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, AliasPath, BaseModel, Field, JsonValue, TypeAdapter

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.adapters.http import RequestPace, SourceClient, SourceError
from vante.config import RechercheEntreprisesSettings
from vante.schema import (
    ArtifactRecord,
    ContractRecord,
    EntityRecord,
    EntityType,
    InvalidIdentifierError,
    RefEndpoint,
    RelationRecord,
    RelationType,
    SubjectOutcomeRecord,
)
from vante.schema.entities import normalize_registry_identifier

COMPANY_SEARCH = "https://recherche-entreprises.api.gouv.fr/search"
"""The company search, whose results carry each company's officers."""

PACE = RequestPace(7, period=1)
"""The source's rate limit, which every run in this process keeps to together."""

_ARTIFACT = "recherche-entreprises.json"
_MASK = re.compile(r"\[(?:PROTÉGÉ|NON-DIFFUSIBLE)\]|^\[[^\]]+\]$")
"""What the register writes for a value it withholds, alone or before a trade name. Any other
value that is nothing but a bracketed word counts too, in case it adds one."""

_STATUSES = {"A": "active", "C": "ceased"}


def _clean(text: str | None) -> str | None:
    if text is None:
        return None
    text.encode()  # A lone surrogate raises a `ValueError`; the store couldn't save it.
    return " ".join(text.split()) or None


type _Text = Annotated[str | None, AfterValidator(_clean)]
"""Text of the source with its spacing cleaned up, `None` where it is empty."""


def _masked(*texts: str | None) -> bool:
    """Whether the register withholds any of `texts`."""
    return any(text is not None and _MASK.search(text) is not None for text in texts)


def _identifiers(*identifiers: str) -> tuple[str, ...]:
    """`identifiers` in canonical form, without the ones their scheme refuses."""
    valid: list[str] = []
    for identifier in identifiers:
        with suppress(InvalidIdentifierError):
            valid.append(normalize_registry_identifier(identifier))
    return tuple(valid)


class _PersonOfficer(BaseModel):
    kind: Literal["personne physique"] = Field(alias="type_dirigeant")
    role: _Text = Field(default=None, alias="qualite")
    first_names: _Text = Field(default=None, alias="prenoms")
    family_name: _Text = Field(default=None, alias="nom")
    born: _Text = Field(default=None, alias="date_de_naissance")

    @property
    def withheld(self) -> bool:
        """Whether the officer opted out of publication."""
        return _masked(self.first_names, self.family_name)

    def entity(self, ref: str, siren: str) -> EntityRecord:
        """The Person, identified within the company `siren` if their month of birth is known.

        Raises `ValueError` for an officer without a family name.
        """
        if self.family_name is None:
            raise ValueError("an officer without a family name")
        # First names first: the order is part of the identifier.
        name = " ".join(filter(None, (self.first_names, self.family_name)))
        month = re.match(r"[0-9]{4}-(?:0[1-9]|1[0-2])(?![0-9])", self.born or "")
        return EntityRecord(
            ref=ref,
            type=EntityType.PERSON,
            value=name,
            identifiers=_identifiers(f"fr-officer:{siren}:{name}:{month[0]}") if month else (),
            attributes={"month_of_birth": month[0]} if month else {},
        )


class _CorporateOfficer(BaseModel):
    kind: Literal["personne morale"] = Field(alias="type_dirigeant")
    role: _Text = Field(default=None, alias="qualite")
    name: _Text = Field(default=None, alias="denomination")
    siren: _Text = None

    @property
    def withheld(self) -> bool:
        return _masked(self.name)

    def entity(self, ref: str, siren: str) -> EntityRecord:
        """The Organization, with its own SIREN if the register has one.

        Raises `ValueError` for an officer without a name.
        """
        if self.name is None:
            raise ValueError("a corporate officer without a name")
        return EntityRecord(
            ref=ref,
            type=EntityType.ORGANIZATION,
            value=self.name,
            identifiers=_identifiers(f"fr-siren:{self.siren}") if self.siren is not None else (),
        )


type _Officer = _PersonOfficer | _CorporateOfficer

_OFFICER: TypeAdapter[_Officer] = TypeAdapter(Annotated[_Officer, Field(discriminator="kind")])


class _Company(BaseModel):
    """One match, as much of it as the adapter reads."""

    siren: str
    legal_name: _Text = Field(default=None, alias="nom_raison_sociale")
    full_name: _Text = Field(default=None, alias="nom_complet")
    """The legal name, or a sole trader's, followed by the trade name and acronym."""
    status: _Text = Field(default=None, alias="etat_administratif")
    legal_form: _Text = Field(default=None, alias="nature_juridique")
    activity: _Text = Field(default=None, alias="activite_principale")
    created: _Text = Field(default=None, alias="date_creation")
    ceased: _Text = Field(default=None, alias="date_fermeture")
    address: _Text = Field(default=None, validation_alias=AliasPath("siege", "adresse"))
    # Not `JsonValue`, which refuses the whole list for one text that isn't valid Unicode.
    officers: list[object] | None = Field(default=None, alias="dirigeants")

    @property
    def name(self) -> str | None:
        return self.full_name if self.legal_name is None else self.legal_name

    def organization(self, ref: str) -> EntityRecord:
        """The Organization with its SIREN.

        Raises `ValueError` for a company without a name or a valid SIREN.
        """
        if self.name is None:
            raise ValueError("a company without a name")
        fields = {
            "company_status": None
            if self.status is None
            else _STATUSES.get(self.status, self.status),
            "legal_form_code": self.legal_form,
            "activity_code": self.activity,
            "date_of_creation": self.created,
            "date_of_cessation": self.ceased,
            "registered_office_address": self.address,
        }
        return EntityRecord(
            ref=ref,
            type=EntityType.ORGANIZATION,
            value=self.name,
            identifiers=(normalize_registry_identifier(f"fr-siren:{self.siren}"),),
            attributes={k: v for k, v in fields.items() if v is not None and not _masked(v)},
        )


class _Answer(BaseModel):
    results: list[object]


class RechercheEntreprisesAdapter:
    """Searches French companies by the name of an input Organization.

    The subject's best matches, `recherche_entreprises.max_matches` of them, become
    Organizations of their own with their SIREN, never the subject: whether one is the same
    organization is the analyst's call. Each officer is `officer_of` their company: a Person
    with their month of birth, or an Organization with its SIREN. The register gives people no
    ID, so their name and month of birth within the company identify them. A person without a month
    of birth and an organization without a SIREN are recorded anew by every run (ADR-0035).

    The store keeps one relation per pair, so several roles of one officer at a company go into
    the relation's `appointments`, which a rerun doesn't update. Officers who opted out of
    publication are left out. So is a match whose own name is withheld, which is a sole trader
    who opted out. Every successful JSON answer goes into one artifact.

    A subject the source won't answer is reported failed or rate limited. One with a match or
    an officer vante can't read is reported failed too, keeping everything else.
    """

    manifest = AdapterManifest(
        name="recherche-entreprises",
        version=__version__,
        accepts=frozenset({EntityType.ORGANIZATION}),
        produces=frozenset({EntityType.ORGANIZATION, EntityType.PERSON}),
        scope=AdapterScope.PASSIVE,
        # One subject a run bounds its waits: 4 attempts of 30 s, with at most 90 s between them
        # (`vante.adapters.http`).
        batch=False,
        timeout=timedelta(minutes=5),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(
        self, context: RunContext[RechercheEntreprisesSettings]
    ) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        register = _Register(SourceClient(context.http, pace=PACE))
        for subject in context.inputs:
            try:
                async for record in register.companies(subject.value, context.settings.max_matches):
                    yield record
            except SourceError as error:
                yield error.outcome(subject.id)
            except ValueError:
                yield SubjectOutcomeRecord(subject=subject.id, status="failed")
        if register.captured:
            yield _write_artifact(context.artifact_dir, register.captured)


class _Register:
    """One run's searches, every answer it read, and its batch-local refs."""

    def __init__(self, source: SourceClient) -> None:
        self._source = source
        self._refs = count(1)
        self.captured: list[dict[str, JsonValue]] = []

    async def companies(self, name: str, limit: int) -> AsyncIterator[ContractRecord]:
        """The top matches for `name` with their officers.

        Raises `SourceError` when the source won't answer, and `ValueError` for an answer vante
        can't read in full, once everything else was yielded.
        """
        found = await self._search({"q": name, "per_page": str(limit)})
        unread: ValueError | None = None
        for raw in found[:limit]:
            try:
                company = _Company.model_validate(raw)
                if _masked(company.name):
                    continue
                organization = company.organization(f"company-{next(self._refs)}")
            except ValueError as error:
                unread = error
                continue
            yield organization
            officers = _Officers(company.siren, organization.ref)
            for row in company.officers or []:
                try:
                    officers.add(_OFFICER.validate_python(row), f"officer-{next(self._refs)}")
                except ValueError as error:
                    unread = error
            for record in officers.records():
                yield record
        if unread is not None:
            raise unread

    async def _search(self, params: dict[str, str]) -> list[object]:
        """The matches for `params`; a successful JSON answer goes into the artifact."""
        params = {**params, "minimal": "true", "include": "siege,dirigeants"}
        reply = await self._source.send("GET", COMPANY_SEARCH, params=params, timeout=30)
        if not reply.is_success:
            raise SourceError(f"GET {COMPANY_SEARCH} answered {reply.status_code}")
        body = reply.json()
        self.captured.append({"url": COMPANY_SEARCH, "params": dict(params), "response": body})
        return _Answer.model_validate(body).results


class _Officers:
    """One company's officers, each once with all their roles."""

    def __init__(self, siren: str, company: str) -> None:
        self._siren = siren
        self._company = company
        self._entities: dict[str, EntityRecord] = {}
        self._roles: dict[str, list[str]] = {}

    def add(self, officer: _Officer, ref: str) -> None:
        """Add one listed role, unless its holder opted out of publication.

        Without an identifier, nothing shows that two rows are one officer, so each stays apart.
        Raises `ValueError` for an officer without a name.
        """
        if officer.withheld:
            return
        entity = officer.entity(ref, self._siren)
        key = entity.identifiers[0] if entity.identifiers else ref
        self._entities.setdefault(key, entity)
        roles = self._roles.setdefault(key, [])
        role = officer.role
        if role is not None and not _masked(role) and role not in roles:
            roles.append(role)

    def records(self) -> Iterator[ContractRecord]:
        for key, entity in self._entities.items():
            yield entity
            attributes: dict[str, JsonValue]
            match self._roles[key]:
                case []:
                    attributes = {}
                case [role]:
                    attributes = {"role": role}
                case roles:
                    attributes = {"appointments": [{"role": role} for role in roles]}
            yield RelationRecord(
                type=RelationType.OFFICER_OF,
                source=RefEndpoint(ref=entity.ref),
                target=RefEndpoint(ref=self._company),
                attributes=attributes,
            )


def _write_artifact(artifact_dir: Path, captured: list[dict[str, JsonValue]]) -> ArtifactRecord:
    text = json.dumps(captured, indent=2, ensure_ascii=False) + "\n"
    # A lone surrogate, which JSON can carry but UTF-8 can't, goes back to its JSON escape.
    content = text.encode(errors="backslashreplace")
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        path=_ARTIFACT, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
    )
