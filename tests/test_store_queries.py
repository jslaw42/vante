"""Read-only graph and listing queries on the project store."""

from datetime import UTC, datetime

import pytest

from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    ClaimStatus,
    Direction,
    EvidenceKind,
    LeadState,
    NewClaim,
    NewLead,
    Relation,
    Store,
    UnknownIdError,
)

INVESTIGATION = "acme"


async def analyst_input(
    store: Store, description: str = "seed", *, investigation: str = INVESTIGATION
) -> VanteId:
    async with store.write() as tx:
        return await tx.record_evidence(AnalystInput(investigation, description))


async def test_list_entities_returns_current_entities_oldest_first_and_excludes_merged(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="example.com"), evidence=evidence
        )
        first_person = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )
        second_person = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=evidence
        )
        merge = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, first_person.id, second_person.id),
                confidence=0.9,
                rationale="same person",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            merge.id, investigation=INVESTIGATION, merge=await tx.merge_preview(merge.id)
        )

    listed = await store.list_entities()

    assert [e.id for e in listed] == [domain.id, first_person.id]


async def test_list_entities_filters_by_type_query_investigation_and_limit(
    store: Store,
) -> None:
    async with store.write() as tx:
        await tx.add_investigation("other")
        v_acme = await tx.record_evidence(AnalystInput(INVESTIGATION, "from acme"))
        v_other = await tx.record_evidence(AnalystInput("other", "from other"))
        acme_domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="Acme_Corp.example"), evidence=v_acme
        )
        # Decoy whose `X` would match `_` if SQL LIKE wildcards were not literal.
        decoy_domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="AcmeXCorp.example"), evidence=v_acme
        )
        other_domain = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="other.example"), evidence=v_other
        )
        acme_email = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value="jane%ops@acme_corp.example"), evidence=v_acme
        )
        # Decoy whose `X` would match `%` if SQL LIKE wildcards were not literal.
        decoy_email = await tx.upsert_entity(
            Entity(type=EntityType.EMAIL, value="janeXops@acme_corp.example"), evidence=v_acme
        )
        ipv6 = await tx.upsert_entity(
            Entity(type=EntityType.IP, value="2001:0db8:0000:0000:0000:0000:0000:0001"),
            evidence=v_acme,
        )
        # Re-citing other_domain under acme makes it visible under both investigations.
        await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="other.example"), evidence=v_acme
        )

    assert [e.id for e in await store.list_entities(entity_type=EntityType.DOMAIN)] == [
        acme_domain.id,
        decoy_domain.id,
        other_domain.id,
    ]
    assert [e.id for e in await store.list_entities(investigation="other")] == [other_domain.id]
    assert [e.id for e in await store.list_entities(investigation=INVESTIGATION)] == [
        acme_domain.id,
        decoy_domain.id,
        other_domain.id,
        acme_email.id,
        decoy_email.id,
        ipv6.id,
    ]
    # Literal substring match: `_` and `%` are not SQL wildcards, case-insensitive,
    # matching both raw value and normalized_key (and excluding X decoys).
    assert [e.id for e in await store.list_entities(query="ACME_CORP")] == [
        acme_domain.id,
        acme_email.id,
        decoy_email.id,
    ]
    assert [e.id for e in await store.list_entities(query="jane%ops")] == [acme_email.id]
    assert [e.id for e in await store.list_entities(query="2001:db8::1")] == [ipv6.id]
    assert [e.id for e in await store.list_entities(limit=2)] == [
        acme_domain.id,
        decoy_domain.id,
    ]


async def test_list_entities_rejects_unknown_investigation_and_non_positive_limit(
    store: Store,
) -> None:
    with pytest.raises(UnknownIdError, match="missing"):
        await store.list_entities(investigation="missing")
    with pytest.raises(ValueError, match="limit"):
        await store.list_entities(limit=0)
    with pytest.raises(ValueError, match="limit"):
        await store.list_entities(limit=-1)
    with pytest.raises(ValueError, match="limit"):
        await store.list_entities(limit=1.5)  # ty: ignore[invalid-argument-type]


async def test_neighbors_traverses_bfs_by_depth_and_excludes_frontier_to_frontier_relations(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        a = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="a.example"), evidence=evidence
        )
        b = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="b.example"), evidence=evidence
        )
        c = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="c.example"), evidence=evidence
        )
        d = await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.1"), evidence=evidence)
        # a -> b, a -> c, b -> c (frontier-to-frontier at depth 1), c -> d (depth 2)
        r_ab = await tx.upsert_relation(
            Relation(RelationType.ALIAS_OF, a.id, b.id), evidence=evidence
        )
        r_ac = await tx.upsert_relation(
            Relation(RelationType.NAME_SERVER, a.id, c.id), evidence=evidence
        )
        r_bc = await tx.upsert_relation(
            Relation(RelationType.ALIAS_OF, b.id, c.id), evidence=evidence
        )
        r_cd = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, c.id, d.id), evidence=evidence
        )

    hop1 = await store.neighbors(a.id, depth=1)

    assert hop1.root == a
    assert [e.id for e in hop1.entities] == [a.id, b.id, c.id]
    assert hop1.distances == {a.id: 0, b.id: 1, c.id: 1}
    assert isinstance(hash(hop1), int)
    # Frontier-to-frontier relation b -> c is NOT traversed when depth=1.
    assert hop1.relations == (r_ab, r_ac)

    hop2 = await store.neighbors(a.id, depth=2)

    assert [e.id for e in hop2.entities] == [a.id, b.id, c.id, d.id]
    assert hop2.distances == {a.id: 0, b.id: 1, c.id: 1, d.id: 2}
    assert hop2.relations == (r_ab, r_ac, r_bc, r_cd)


async def test_neighbors_honours_direction_and_relation_type_filters(store: Store) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        root = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="root.example"), evidence=evidence
        )
        parent = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="parent.example"), evidence=evidence
        )
        ip = await tx.upsert_entity(
            Entity(type=EntityType.IP, value="192.0.2.2"), evidence=evidence
        )
        mx = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="mx.example"), evidence=evidence
        )
        incoming = await tx.upsert_relation(
            Relation(RelationType.ALIAS_OF, parent.id, root.id), evidence=evidence
        )
        out_ip = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, root.id, ip.id), evidence=evidence
        )
        out_mx = await tx.upsert_relation(
            Relation(RelationType.MAIL_HANDLED_BY, root.id, mx.id), evidence=evidence
        )

    out_only = await store.neighbors(root.id, direction=Direction.OUT)
    assert [e.id for e in out_only.entities] == [root.id, ip.id, mx.id]
    assert out_only.relations == (out_ip, out_mx)

    in_only = await store.neighbors(root.id, direction=Direction.IN)
    assert [e.id for e in in_only.entities] == [root.id, parent.id]
    assert in_only.relations == (incoming,)

    filtered = await store.neighbors(root.id, relation_types=[RelationType.RESOLVES_TO])
    assert [e.id for e in filtered.entities] == [root.id, ip.id]
    assert filtered.relations == (out_ip,)

    empty_filter = await store.neighbors(root.id, relation_types=[])
    assert empty_filter.entities == (root,)
    assert empty_filter.relations == ()
    assert empty_filter.distances == {root.id: 0}


async def test_neighbors_handles_cycles_and_follows_merged_entity_redirects(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        a = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="a.example"), evidence=evidence
        )
        b = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="b.example"), evidence=evidence
        )
        r_ab = await tx.upsert_relation(
            Relation(RelationType.ALIAS_OF, a.id, b.id), evidence=evidence
        )
        r_ba = await tx.upsert_relation(
            Relation(RelationType.ALIAS_OF, b.id, a.id), evidence=evidence
        )

        p1 = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )
        p2 = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=evidence
        )
        owns = await tx.upsert_relation(Relation(RelationType.OWNS, p2.id, a.id), evidence=evidence)
        merge = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, p1.id, p2.id),
                confidence=0.95,
                rationale="same",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            merge.id, investigation=INVESTIGATION, merge=await tx.merge_preview(merge.id)
        )

    cycle = await store.neighbors(a.id, depth=5)
    assert [e.id for e in cycle.entities] == [a.id, b.id, p1.id]
    assert cycle.distances == {a.id: 0, b.id: 1, p1.id: 1}
    assert r_ab in cycle.relations
    assert r_ba in cycle.relations
    assert any(
        r.type is RelationType.OWNS and r.source == p1.id and r.target == a.id
        for r in cycle.relations
    )
    assert owns.type is RelationType.OWNS

    redirected = await store.neighbors(p2.id, depth=1)
    assert redirected.root.id == p1.id
    assert [e.id for e in redirected.entities] == [a.id, p1.id]


async def test_neighbors_rejects_unknown_entity_and_invalid_depth(store: Store) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        a = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="a.example"), evidence=evidence
        )

    with pytest.raises(UnknownIdError, match="e999"):
        await store.neighbors(VanteId.parse("e999"))
    with pytest.raises(ValueError, match="depth"):
        await store.neighbors(a.id, depth=0)
    with pytest.raises(ValueError, match="depth"):
        await store.neighbors(a.id, depth=True)
    with pytest.raises(ValueError, match="depth"):
        await store.neighbors(a.id, depth=1.5)  # ty: ignore[invalid-argument-type]


async def test_graph_snapshot_returns_current_entities_and_filtered_relations(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        d = await tx.upsert_entity(
            Entity(type=EntityType.DOMAIN, value="example.com"), evidence=evidence
        )
        ip = await tx.upsert_entity(
            Entity(type=EntityType.IP, value="192.0.2.1"), evidence=evidence
        )
        p1 = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=evidence
        )
        p2 = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=evidence
        )
        rel_ip = await tx.upsert_relation(
            Relation(RelationType.RESOLVES_TO, d.id, ip.id), evidence=evidence
        )
        rel_owns = await tx.upsert_relation(
            Relation(RelationType.OWNS, p1.id, d.id), evidence=evidence
        )
        merge = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.SAME_AS, p1.id, p2.id),
                confidence=0.95,
                rationale="same",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(
            merge.id, investigation=INVESTIGATION, merge=await tx.merge_preview(merge.id)
        )
        # Unconfirmed claim must not appear in graph_snapshot.
        await tx.propose_claim(
            NewClaim(
                Relation(RelationType.ALIAS_OF, d.id, d.id),
                confidence=0.5,
                rationale="guess",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )

    full = await store.graph_snapshot()
    assert [e.id for e in full.entities] == [d.id, ip.id, p1.id]
    assert full.relations == (rel_ip, rel_owns)

    filtered = await store.graph_snapshot(relation_types=[RelationType.RESOLVES_TO])
    assert [e.id for e in filtered.entities] == [d.id, ip.id, p1.id]
    assert filtered.relations == (rel_ip,)

    empty = await store.graph_snapshot(relation_types=[])
    assert [e.id for e in empty.entities] == [d.id, ip.id, p1.id]
    assert empty.relations == ()


async def test_list_evidence_filters_by_investigation_kind_and_limit(store: Store) -> None:
    started = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
    ended = datetime(2026, 12, 17, 10, 1, tzinfo=UTC)
    async with store.write() as tx:
        await tx.add_investigation("other")
        v1 = await tx.record_evidence(AnalystInput(INVESTIGATION, "seed in acme"))
        v2 = await tx.record_evidence(
            AdapterRun(
                investigation=INVESTIGATION,
                adapter="dns",
                adapter_version="1.0",
                contract_version="1.0",
                image_digest=None,
                command="dns 1.0 on e1",
                started_at=started,
                ended_at=ended,
                egress="direct",
                endpoint="https://dns.quad9.net/dns-query",
                exit_status=0,
            )
        )
        v3 = await tx.record_evidence(AnalystInput("other", "seed in other"))

    assert [e.id for e in await store.list_evidence()] == [v1, v2, v3]
    assert [e.id for e in await store.list_evidence(investigation=INVESTIGATION)] == [v1, v2]
    assert [e.id for e in await store.list_evidence(kind=EvidenceKind.ADAPTER_RUN)] == [v2]
    assert [e.id for e in await store.list_evidence(kind=EvidenceKind.ANALYST_INPUT, limit=1)] == [
        v1
    ]

    with pytest.raises(UnknownIdError, match="missing"):
        await store.list_evidence(investigation="missing")
    with pytest.raises(ValueError, match="limit"):
        await store.list_evidence(limit=0)
    with pytest.raises(ValueError, match="limit"):
        await store.list_evidence(limit=1.5)  # ty: ignore[invalid-argument-type]


async def test_subject_hosts_are_the_projects_domains_and_ips_held_as_facts(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        await tx.upsert_entity(Entity(type=EntityType.DOMAIN, value="Acme.COM."), evidence=evidence)
        await tx.upsert_entity(Entity(type=EntityType.IP, value="192.0.2.1"), evidence=evidence)
        await tx.upsert_entity(
            Entity(type=EntityType.URL, value="https://news.example.org/"), evidence=evidence
        )
        confirmed = await tx.propose_claim(
            NewClaim(
                Entity(type=EntityType.DOMAIN, value="acme.io"),
                confidence=0.8,
                rationale="named on the team page",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        await tx.confirm_claim(confirmed.id, investigation=INVESTIGATION)
        # A proposed claim isn't held until the analyst confirms it.
        await tx.propose_claim(
            NewClaim(
                Entity(type=EntityType.DOMAIN, value="acme.net"),
                confidence=0.5,
                rationale="a guess",
                evidence=[evidence],
            ),
            investigation=INVESTIGATION,
        )
        in_transaction = await tx.subject_hosts()

    hosts = await store.subject_hosts()

    assert hosts == in_transaction
    assert hosts.domains == {"acme.com", "acme.io"}
    assert hosts.ips == {"192.0.2.1"}


async def test_completion_items_are_current_entities_one_investigations_leads_and_all_claims(
    store: Store,
) -> None:
    evidence = await analyst_input(store)
    async with store.write() as tx:
        await tx.add_investigation("other")
        jane, duplicate = [
            await tx.upsert_entity(Entity(type=EntityType.PERSON, value=name), evidence=evidence)
            for name in ("Jane Doe", "J. Doe")
        ]
        lead, _ = [
            await tx.create_lead(
                investigation, NewLead("person-profiler", [jane.id], "Look Jane up", Actor.ANALYST)
            )
            for investigation in (INVESTIGATION, "other")
        ]
        same, pending = [
            await tx.propose_claim(
                NewClaim(
                    asserts, confidence=0.9, rationale="it looks that way", evidence=[evidence]
                ),
                investigation="other",
            )
            for asserts in (
                Relation(RelationType.SAME_AS, jane.id, duplicate.id),
                Entity(type=EntityType.ORGANIZATION, value="Acme"),
            )
        ]

    preview = await store.merge_preview(same.id)
    async with store.write() as tx:
        await tx.confirm_claim(same.id, investigation=INVESTIGATION, merge=preview)

    items = await store.completion_items(INVESTIGATION)
    assert items.entities == ((jane.id, EntityType.PERSON, "Jane Doe"),)
    assert items.leads == ((lead.id, LeadState.PROPOSED, "person-profiler"),)
    assert items.claims == (
        (same.id, ClaimStatus.CONFIRMED),
        (pending.id, ClaimStatus.PROPOSED),
    )
    with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
        await store.completion_items("nope")
