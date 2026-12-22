"""The native gravatar adapter: the Gravatar profile of an email address (M6, Emails and IPs).

Gravatar's API answers without a key, with fewer profile fields and at most 4 verified accounts.
Its rate-limit headers allow 100 such requests an hour. The adapter sets no pace for that: an
hourly limit would hold a run for up to an hour, so a run over it reports `rate_limited`.
"""

import hashlib
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue

from vante import __version__
from vante.adapters.base import AdapterManifest, AdapterScope, RunContext
from vante.adapters.http import SourceClient, SourceError
from vante.schema import (
    ArtifactRecord,
    ClaimedRelationRecord,
    ClaimRecord,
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
)
from vante.schema.entities import normalize_domain, normalize_email, normalize_platform

PROFILES = "https://api.gravatar.com/v3/profiles"
"""Gravatar's profiles, each at the SHA-256 hash of its owner's primary address."""

_ARTIFACT = "gravatar.json"

# Services whose accounts live on an instance, which is the Platform (ADR-0032).
_FEDERATED = frozenset({"mastodon", "mastodonsocial", "mastodongeneric", "fediverse"})

# The owner writes the name and company, and Gravatar checks neither.
_PERSON_CONFIDENCE = 0.5
_EMPLOYER_CONFIDENCE = 0.4


class _VerifiedAccount(BaseModel):
    service_type: str
    url: str
    is_hidden: bool

    def platform(self) -> str:
        """The Platform the account is on. Raises `ValueError` when it names none."""
        service = self.service_type.lower()
        if service in _FEDERATED:
            return normalize_platform(normalize_domain(urlsplit(self.url).hostname or ""))
        return normalize_platform(service)


class _SectionVisibility(BaseModel):
    hidden_verified_accounts: bool = False


class _ProfileFields(BaseModel):
    """The profile fields that become attributes of `has_account_on`."""

    profile_url: str
    avatar_url: str | None = None
    avatar_alt_text: str | None = None
    location: str | None = None
    description: str | None = None
    job_title: str | None = None
    pronunciation: str | None = None
    pronouns: str | None = None


class _Profile(_ProfileFields):
    """One profile, as much of it as the adapter reads."""

    display_name: str | None = None
    company: str | None = None
    verified_accounts: list[JsonValue] = []
    section_visibility: _SectionVisibility = _SectionVisibility()

    def attributes(self) -> dict[str, JsonValue]:
        """The profile's filled-in fields, without the name and company, which are claims."""
        fields = self.model_dump(include=set(_ProfileFields.model_fields))
        return {name: value for name, value in fields.items() if value}


class GravatarAdapter:
    """Looks up the Gravatar profile of each input Email by its address's SHA-256 hash.

    The email `has_account_on` the Gravatar platform, with the profile's fields as attributes,
    and on the platform of each verified account the owner doesn't hide, with the account's URL.
    The display name and company are only what the owner wrote, so the Person, that they `owns`
    the email, and that they are `employed_by` the company are claims (ADR-0003). A company
    without a display name has no Person to employ, so it stays in the artifact only. All
    profile text is untrusted (ADR-0034). Every answer goes into one JSON artifact.

    An address without a profile gives nothing, which is a result. A subject Gravatar won't
    answer is reported failed or rate limited. One with an account vante can't read is reported
    failed too, keeping everything else found for it.
    """

    manifest = AdapterManifest(
        name="gravatar",
        version=__version__,
        accepts=frozenset({EntityType.EMAIL}),
        produces=frozenset({EntityType.PLATFORM, EntityType.PERSON, EntityType.ORGANIZATION}),
        scope=AdapterScope.PASSIVE,
        # One subject a run bounds its waits: 4 attempts, with at most 90 s between them
        # (`vante.adapters.http`).
        batch=False,
        timeout=timedelta(minutes=5),
        proxy=True,
        required_keys=frozenset(),
    )

    async def run(self, context: RunContext[None]) -> AsyncIterator[ContractRecord]:
        yield self.manifest.header()
        lookup = _Lookup(SourceClient(context.http))
        for subject in context.inputs:
            status = await lookup.run(subject.id, subject.value)
            if status is not None:
                yield SubjectOutcomeRecord(subject=subject.id, status=status)
        for record in lookup.records():
            yield record
        if lookup.captured:
            yield _write_artifact(context.artifact_dir, lookup.captured)


class _Lookup:
    """The accounts and claims a run finds, and every answer it read."""

    def __init__(self, source: SourceClient) -> None:
        self._source = source
        self._platforms: dict[str, EntityRecord] = {}
        self._relations: list[RelationRecord] = []
        self._claims: list[ClaimRecord] = []
        self.captured: list[dict[str, JsonValue]] = []

    async def run(self, email: VanteId, address: str) -> SubjectStatus | None:
        """Look up the profile of `address`: the subject's outcome, if not ok."""
        try:
            profile = await self._read(address)
        except SourceError as error:
            return error.status
        except ValueError:
            return "failed"
        if profile is None:
            return None
        self._record_account(email, "gravatar", profile.attributes())
        self._claim_owner(email, profile)
        if profile.section_visibility.hidden_verified_accounts:
            return None
        return self._verified_accounts(email, profile.verified_accounts)

    def records(self) -> list[ContractRecord]:
        return [*self._platforms.values(), *self._relations, *self._claims]

    async def _read(self, address: str) -> _Profile | None:
        """The address's profile, or `None` without one; the answer goes into the artifact.

        Raises `SourceError` when Gravatar won't answer, and `ValueError` for an answer that is
        no profile.
        """
        digest = hashlib.sha256(normalize_email(address).encode()).hexdigest()
        url = f"{PROFILES}/{digest}"
        reply = await self._source.send("GET", url, timeout=10)
        if not reply.is_success and reply.status_code != 404:
            raise SourceError(f"GET {url} answered {reply.status_code}")
        body = reply.json()
        self.captured.append({"url": url, "status": reply.status_code, "response": body})
        return None if reply.status_code == 404 else _Profile.model_validate(body)

    def _verified_accounts(self, email: VanteId, accounts: list[JsonValue]) -> SubjectStatus | None:
        """Record the accounts that aren't hidden: `failed` if vante can't read one."""
        status: SubjectStatus | None = None
        urls: dict[str, list[JsonValue]] = {}
        for raw in accounts:
            try:
                account = _VerifiedAccount.model_validate(raw)
                if not account.is_hidden:
                    urls.setdefault(account.platform(), []).append(account.url)
            except ValueError:
                status = "failed"
        for platform, found in urls.items():
            # One relation covers every account on a platform. The store adds missing attributes
            # but never changes one, so a second account verified later needs its own attribute.
            self._record_account(
                email,
                platform,
                {"profile_url": found[0]} if len(found) == 1 else {"profile_urls": found},
            )
        return status

    def _record_account(
        self, email: VanteId, platform: str, attributes: dict[str, JsonValue]
    ) -> None:
        entity = self._platforms.setdefault(
            platform,
            EntityRecord(
                ref=f"platform{len(self._platforms) + 1}", type=EntityType.PLATFORM, value=platform
            ),
        )
        self._relations.append(
            RelationRecord(
                type=RelationType.HAS_ACCOUNT_ON,
                source=IdEndpoint(id=email),
                target=RefEndpoint(ref=entity.ref),
                attributes=attributes,
            )
        )

    def _claim_owner(self, email: VanteId, profile: _Profile) -> None:
        """Claim who the profile says owns the address and employs them.

        The rationales don't quote the profile, so its text stays in the claimed values.
        """
        name = (profile.display_name or "").strip()
        company = (profile.company or "").strip()
        if not name:
            return
        person = EntityRecord(ref=f"person-{email}", type=EntityType.PERSON, value=name)
        self._claim(
            person, _PERSON_CONFIDENCE, "The display name on the address's Gravatar profile."
        )
        self._claim(
            ClaimedRelationRecord(
                type=RelationType.OWNS,
                source=RefEndpoint(ref=person.ref),
                target=IdEndpoint(id=email),
            ),
            _PERSON_CONFIDENCE,
            "The Gravatar profile of this address shows this display name, which its owner wrote.",
        )
        if not company:
            return
        employer = EntityRecord(
            ref=f"employer-{email}", type=EntityType.ORGANIZATION, value=company
        )
        self._claim(
            employer, _EMPLOYER_CONFIDENCE, "The company on the address's Gravatar profile."
        )
        self._claim(
            ClaimedRelationRecord(
                type=RelationType.EMPLOYED_BY,
                source=RefEndpoint(ref=person.ref),
                target=RefEndpoint(ref=employer.ref),
            ),
            _EMPLOYER_CONFIDENCE,
            "One Gravatar profile shows this name and company, both written by its owner.",
        )

    def _claim(
        self, asserts: EntityRecord | ClaimedRelationRecord, confidence: float, rationale: str
    ) -> None:
        self._claims.append(
            ClaimRecord(asserts=asserts, confidence=confidence, rationale=rationale)
        )


def _write_artifact(artifact_dir: Path, captured: list[dict[str, JsonValue]]) -> ArtifactRecord:
    content = (json.dumps(captured, indent=2, ensure_ascii=False) + "\n").encode()
    (artifact_dir / _ARTIFACT).write_bytes(content)
    return ArtifactRecord(
        path=_ARTIFACT, sha256=hashlib.sha256(content).hexdigest(), media_type="application/json"
    )
