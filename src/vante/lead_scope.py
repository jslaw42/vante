"""A lead's scope, decided per adapter and subject (ADR-0031, ADR-0033).

Every adapter on a specialist's allowlist, available or not (ADR-0031), paired with every lead
subject it accepts, has a scope: a passive or active adapter's own, and a `per-host` adapter's
depending on whether the subject is a URL on a **subject host**. In an investigation without
active scope, the active pairs are left off the lead's effective allowlist, and a subject left
with no adapter stays out of the lead. A lead's scope is the widest over the pairs that remain.

`classify_lead` decides it from values; `lead_scope` reads the subjects and the project's
subject hosts first. Proposals, approvals, the dispatcher and the specialist's `run_adapter`
all classify through here, and the runner rechecks every run (`vante.runner`).
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from vante.schema import AdapterScope, EntityType, Scope, SubjectHosts, VanteId
from vante.store import StoredEntity

ALLOW_ACTIVE_HINT = "set allow_active = true in this investigation's vante.toml to permit it"


class Allowlisted(Protocol):
    """An adapter on a specialist's allowlist, as classification needs it."""

    @property
    def name(self) -> str: ...

    @property
    def scope(self) -> AdapterScope: ...

    @property
    def accepts(self) -> Collection[EntityType]: ...


class _Reader(Protocol):
    """A store or a transaction: what `lead_scope` reads."""

    async def get_entity(self, entity: VanteId) -> StoredEntity: ...

    async def subject_hosts(self) -> SubjectHosts: ...


@dataclass(frozen=True, kw_only=True)
class Pair:
    """One adapter on one lead subject, and its scope there."""

    adapter: str
    subject: StoredEntity
    scope: Scope
    subject_host: str | None = None
    """The held Domain or IP that makes a `per-host` adapter active here; `None` otherwise."""

    def describe(self) -> str:
        """E.g. ``fetch-page on e3 (acme.com is a subject host)``."""
        why = (
            "an active adapter"
            if self.subject_host is None
            else f"{self.subject_host} is a subject host"
        )
        return f"{self.adapter} on {self.subject.id} ({why})"


@dataclass(frozen=True, kw_only=True)
class LeadScope:
    """A lead's classification: the pairs on its effective allowlist and what was left off."""

    pairs: tuple[Pair, ...]
    """The adapter-subject pairs on the lead's effective allowlist."""
    left_off: tuple[Pair, ...]
    """Active pairs the investigation scope leaves off the effective allowlist."""
    subjects: tuple[StoredEntity, ...]
    """The subjects that stay in the lead, in the order given."""
    left_out: tuple[StoredEntity, ...]
    """Subjects every adapter that takes them was left off for, so they stay out."""

    @property
    def scope(self) -> Scope:
        """The widest scope over the pairs on the effective allowlist; passive for none."""
        active = any(p.scope is Scope.ACTIVE for p in self.pairs)
        return Scope.ACTIVE if active else Scope.PASSIVE

    def left_off_pair(self, adapter: str, subject: VanteId) -> Pair | None:
        """The pair of `adapter` on `subject` if it was left off, else `None`."""
        return next(
            (p for p in self.left_off if p.adapter == adapter and p.subject.id == subject), None
        )

    def active_pairs(self) -> str:
        """The active pairs on the effective allowlist, described; empty for a passive lead."""
        return "; ".join(p.describe() for p in self.pairs if p.scope is Scope.ACTIVE)

    def explanation(self) -> str | None:
        """Why pairs were left off and subjects left out, for the proposal; `None` if none."""
        if not self.left_off and not self.left_out:
            return None
        pairs = "; ".join(p.describe() for p in self.left_off)
        text = (
            (
                f"Left off as active scope, which this investigation doesn't permit "
                f"({ALLOW_ACTIVE_HINT}): {pairs}."
            )
            if pairs
            else ""
        )
        if self.left_out:
            ids = ", ".join(str(s.id) for s in self.left_out)
            verb = "stays" if len(self.left_out) == 1 else "stay"
            text += f" {ids} {verb} out of the lead: no adapter is left for it."
        return text.strip()


def classify_lead(
    adapters: Iterable[Allowlisted],
    subjects: Sequence[StoredEntity],
    hosts: SubjectHosts,
    *,
    allow_active: bool,
) -> LeadScope:
    """Classify a lead of a specialist with `adapters` on `subjects` (ADR-0033).

    Subjects without a permitted adapter are excluded.
    """
    allowlist = tuple(adapters)
    kept_pairs: list[Pair] = []
    left_off: list[Pair] = []
    kept: list[StoredEntity] = []
    left_out: list[StoredEntity] = []
    for subject in subjects:
        pairs = [_pair(a, subject, hosts) for a in allowlist if subject.type in a.accepts]
        permitted = [p for p in pairs if allow_active or p.scope is Scope.PASSIVE]
        left_off.extend(p for p in pairs if p not in permitted)
        kept_pairs.extend(permitted)
        (kept if permitted else left_out).append(subject)
    return LeadScope(
        pairs=tuple(kept_pairs),
        left_off=tuple(left_off),
        subjects=tuple(kept),
        left_out=tuple(left_out),
    )


async def lead_scope(
    reader: _Reader,
    adapters: Iterable[Allowlisted],
    subjects: Sequence[VanteId],
    *,
    allow_active: bool,
) -> LeadScope:
    """`classify_lead` on the current entities of `subjects` (following merges, each once)
    and the project's subject hosts, as `reader` sees them."""
    resolved: dict[VanteId, StoredEntity] = {}
    for subject in subjects:
        entity = await reader.get_entity(subject)
        resolved.setdefault(entity.id, entity)
    hosts = await reader.subject_hosts()
    return classify_lead(adapters, list(resolved.values()), hosts, allow_active=allow_active)


def _pair(adapter: Allowlisted, subject: StoredEntity, hosts: SubjectHosts) -> Pair:
    value = subject.normalized_key or subject.value
    scope = adapter.scope.on(subject.type, value, hosts)
    host = None
    if adapter.scope is AdapterScope.PER_HOST and scope is Scope.ACTIVE:
        host = hosts.covering(value)
    return Pair(adapter=adapter.name, subject=subject, scope=scope, subject_host=host)
