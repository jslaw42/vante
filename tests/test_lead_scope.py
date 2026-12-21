"""A lead's scope over the adapter-subject pairs on its effective allowlist (ADR-0033)."""

from dataclasses import dataclass, field

from vante.lead_scope import classify_lead
from vante.schema import AdapterScope, EntityType, IdKind, Scope, SubjectHosts, VanteId
from vante.store import StoredEntity

HOSTS = SubjectHosts(domains=frozenset({"acme.com"}))


@dataclass(frozen=True)
class FakeAdapter:
    name: str
    scope: AdapterScope
    accepts: frozenset[EntityType] = field(default=frozenset({EntityType.URL}))


FETCH = FakeAdapter("fetch-page", AdapterScope.PER_HOST)
ARCHIVE = FakeAdapter("archive-page", AdapterScope.PASSIVE)
PAGE_READER = (ARCHIVE, FETCH)


def url(number: int, value: str) -> StoredEntity:
    return StoredEntity(
        id=VanteId(IdKind.ENTITY, number),
        type=EntityType.URL,
        value=value,
        normalized_key=value,
        attributes={},
        evidence=(),
    )


TEAM = url(3, "https://www.acme.com/team")
NEWS = url(4, "https://news.example.org/acme")


def test_a_passive_investigation_reads_a_subject_hosts_page_from_the_archive_only() -> None:
    scope = classify_lead(PAGE_READER, [TEAM, NEWS], HOSTS, allow_active=False)

    assert scope.scope is Scope.PASSIVE
    assert scope.subjects == (TEAM, NEWS)
    assert scope.left_out == ()
    assert [(p.adapter, p.subject, p.subject_host) for p in scope.left_off] == [
        ("fetch-page", TEAM, "acme.com")
    ]
    assert [(p.adapter, p.subject.id) for p in scope.pairs] == [
        ("archive-page", TEAM.id),
        ("archive-page", NEWS.id),
        ("fetch-page", NEWS.id),
    ]
    explanation = scope.explanation()
    assert explanation is not None
    assert "fetch-page on e3" in explanation
    assert "acme.com is a subject host" in explanation
    assert "allow_active = true" in explanation


def test_an_investigation_with_active_scope_keeps_every_pair_and_the_lead_is_active() -> None:
    scope = classify_lead(PAGE_READER, [TEAM, NEWS], HOSTS, allow_active=True)

    assert scope.scope is Scope.ACTIVE
    assert scope.left_off == ()
    assert scope.explanation() is None
    assert scope.active_pairs() == "fetch-page on e3 (acme.com is a subject host)"


def test_a_lead_off_subject_hosts_is_passive_in_any_investigation() -> None:
    for allow_active in (False, True):
        scope = classify_lead(PAGE_READER, [NEWS], HOSTS, allow_active=allow_active)
        assert scope.scope is Scope.PASSIVE
        assert scope.left_off == ()


def test_a_subject_left_with_no_adapter_stays_out_of_the_lead_and_says_why() -> None:
    scope = classify_lead([FETCH], [TEAM, NEWS], HOSTS, allow_active=False)

    assert scope.subjects == (NEWS,)
    assert scope.left_out == (TEAM,)
    explanation = scope.explanation()
    assert explanation is not None
    assert "e3 stays out of the lead" in explanation


def test_an_active_adapter_is_left_off_every_subject_in_a_passive_investigation() -> None:
    active = FakeAdapter("crawler", AdapterScope.ACTIVE)
    scope = classify_lead([ARCHIVE, active], [NEWS], HOSTS, allow_active=False)

    assert scope.scope is Scope.PASSIVE
    assert [(p.adapter, p.subject_host) for p in scope.left_off] == [("crawler", None)]
    explanation = scope.explanation()
    assert explanation is not None
    assert "crawler on e4 (an active adapter)" in explanation


def test_a_subject_no_adapter_takes_stays_out() -> None:
    domain = StoredEntity(
        id=VanteId(IdKind.ENTITY, 9),
        type=EntityType.DOMAIN,
        value="acme.com",
        normalized_key="acme.com",
        attributes={},
        evidence=(),
    )
    scope = classify_lead(PAGE_READER, [domain], HOSTS, allow_active=False)

    assert scope.subjects == ()
    assert scope.left_out == (domain,)
    assert scope.scope is Scope.PASSIVE
