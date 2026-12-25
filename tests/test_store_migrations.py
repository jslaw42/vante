"""Schema migrations (including from version 1 databases), investigation purpose and briefs."""

import sqlite3
from importlib import resources
from pathlib import Path

import pytest

from vante.schema import EntityType, IdKind, RelationType, Scope, VanteId
from vante.store import (
    Actor,
    AdapterRun,
    AnalystInput,
    ClaimStatus,
    LeadState,
    LeadTransition,
    NewClaim,
    NewLead,
    Store,
    TokenUsage,
    UnknownIdError,
)
from vante.store._db import _statements


def _build_v1_database(project_dir: Path) -> None:
    """Create a vante.db at schema version 1 with representative data."""
    sql = (
        resources.files("vante.store.migrations")
        .joinpath("0001_initial.sql")
        .read_text(encoding="utf-8")
    )
    conn = sqlite3.connect(project_dir / "vante.db", isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO investigations (id, name, created_at) "
            "VALUES (1, 'acme', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            """
            INSERT INTO evidence (id, kind, investigation_id, recorded_at, description)
            VALUES (1, 'analyst_input', 1, '2026-01-01T00:01:00+00:00', 'initial seed')
            """
        )
        conn.execute(
            """
            INSERT INTO entities (id, type, value, normalized_key, attributes)
            VALUES
                (1, 'domain', 'example.com', 'example.com', '{}'),
                (2, 'ip', '192.0.2.1', '192.0.2.1', '{}')
            """
        )
        conn.execute("INSERT INTO entity_evidence (entity_id, evidence_id) VALUES (1, 1), (2, 1)")
        conn.execute(
            """
            INSERT INTO relations (id, type, source_id, target_id, attributes)
            VALUES (1, 'resolves_to', 1, 2, '{}')
            """
        )
        conn.execute("INSERT INTO relation_evidence (relation_id, evidence_id) VALUES (1, 1)")
        conn.execute(
            """
            INSERT INTO claims (
                id, status, confidence, rationale, proposed_at, asserts, type, value, attributes
            )
            VALUES (
                1, 'proposed', 0.8, 'mentioned on page', '2026-01-01T00:02:00+00:00',
                'entity', 'person', 'Jane Doe', '{}'
            )
            """
        )
        conn.execute("INSERT INTO claim_evidence (claim_id, evidence_id) VALUES (1, 1)")
        conn.execute("COMMIT")
    finally:
        conn.close()


def _build_v2_database(project_dir: Path) -> None:
    """Create a vante.db at schema version 2 (with seeds), before leads existed."""
    _build_v1_database(project_dir)
    sql = (
        resources.files("vante.store.migrations")
        .joinpath("0002_seeds.sql")
        .read_text(encoding="utf-8")
    )
    conn = sqlite3.connect(project_dir / "vante.db", isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 2")
        conn.execute("INSERT INTO seeds (investigation_id, entity_id) VALUES (1, 1)")
        conn.execute("COMMIT")
    finally:
        conn.close()


async def test_investigation_purpose_and_brief_round_trip(tmp_path: Path) -> None:
    async with await Store.open(tmp_path) as store:
        async with store.write() as tx:
            created = await tx.add_investigation("acme", purpose="Assess external perimeter")
            bare = await tx.add_investigation("empty")

        assert created.purpose == "Assess external perimeter"
        assert created.brief is None
        assert created.brief_updated_at is None
        assert bare.purpose == ""
        assert bare.brief is None
        assert bare.brief_updated_at is None

        fetched = await store.get_investigation("acme")
        assert fetched == created

        async with store.write() as tx:
            with_brief = await tx.set_brief("acme", "Key domain is example.com.")

        assert with_brief.purpose == "Assess external perimeter"
        assert with_brief.brief == "Key domain is example.com."
        assert with_brief.brief_updated_at is not None
        assert with_brief.brief_updated_at.tzinfo is not None
        assert await store.get_investigation("acme") == with_brief

        async with store.write() as tx:
            updated = await tx.set_brief("acme", "Updated brief with new hosts.")

        assert updated.brief == "Updated brief with new hosts."
        assert updated.brief_updated_at is not None
        assert updated.brief_updated_at >= with_brief.brief_updated_at
        assert await store.investigations() == [updated, bare]


async def test_get_investigation_and_set_brief_refuse_unknown_investigation(
    tmp_path: Path,
) -> None:
    async with await Store.open(tmp_path) as store:
        with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
            await store.get_investigation("nope")
        with pytest.raises(UnknownIdError, match="no investigation named 'nope'"):
            async with store.write() as tx:
                await tx.set_brief("nope", "summary")


async def test_migrating_a_version_1_database_preserves_data_and_enables_new_features(
    tmp_path: Path,
) -> None:
    _build_v1_database(tmp_path)

    async with await Store.open(tmp_path) as store:
        inv = await store.get_investigation("acme")
        assert inv.name == "acme"
        assert inv.purpose == ""
        assert inv.brief is None
        assert inv.brief_updated_at is None

        domain = await store.get_entity(VanteId(IdKind.ENTITY, 1))
        ip = await store.get_entity(VanteId(IdKind.ENTITY, 2))
        assert domain.identifiers == ()
        assert domain.type is EntityType.DOMAIN
        assert ip.type is EntityType.IP
        [rel] = await store.relations_of(domain.id)
        assert rel.type is RelationType.RESOLVES_TO
        assert rel.target == ip.id
        [claim] = await store.claims(ClaimStatus.PROPOSED)
        assert claim.id == VanteId(IdKind.CLAIM, 1)
        assert await store.seeds("acme") == []

        async with store.write() as tx:
            await tx.add_seed("acme", domain.id)
            updated = await tx.set_brief("acme", "Migrated brief")
            lead = await tx.create_lead(
                "acme",
                NewLead(
                    "infra-mapper",
                    [domain.id, ip.id],
                    "Map subdomains",
                    scope=Scope.PASSIVE,
                    proposed_by=Actor.BLACKBOARD,
                    depth=0,
                ),
            )
            approved = await tx.transition_lead(
                lead.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST)
            )
            usage = await tx.record_usage(
                "acme",
                TokenUsage(
                    role="specialist",
                    model="anthropic:claude-haiku-4-5",
                    input_tokens=100,
                    output_tokens=25,
                ),
                lead=lead.id,
            )

        assert updated.brief == "Migrated brief"
        assert await store.seeds("acme") == [domain]
        assert await store.get_lead(lead.id) == approved
        assert len(await store.audit_log("acme")) == 2
        assert await store.list_usage("acme") == [usage]


async def test_migrating_a_v2_database_preserves_seeds(tmp_path: Path) -> None:
    _build_v2_database(tmp_path)

    async with await Store.open(tmp_path) as store:
        inv = await store.get_investigation("acme")
        assert inv.purpose == ""
        assert inv.brief is None
        [seed] = await store.seeds("acme")
        assert seed.id == VanteId(IdKind.ENTITY, 1)
        assert await store.list_leads("acme") == []
        assert await store.audit_log("acme") == []
        assert await store.list_usage("acme") == []


def _build_v3_database(project_dir: Path) -> None:
    """Create a vante.db at schema version 3 with an existing investigation audit row."""
    _build_v2_database(project_dir)
    sql = (
        resources.files("vante.store.migrations")
        .joinpath("0003_leads_audit_brief_usage.sql")
        .read_text(encoding="utf-8")
    )
    conn = sqlite3.connect(project_dir / "vante.db", isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 3")
        conn.execute(
            """
            INSERT INTO audit_log (
                recorded_at, investigation_id, actor, action, subject_id, details
            )
            VALUES ('2026-01-01T00:03:00+00:00', 1, 'analyst', 'investigation_created', NULL, '{}')
            """
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


async def test_migrating_a_v3_database_preserves_audit_log_and_allows_project_level_entries(
    tmp_path: Path,
) -> None:
    _build_v3_database(tmp_path)

    async with await Store.open(tmp_path) as store:
        [existing] = await store.audit_log("acme")
        assert existing.investigation == "acme"
        assert existing.actor is Actor.ANALYST
        assert existing.action == "investigation_created"

        async with store.write() as tx:
            project_entry = await tx.append_audit(
                None,
                actor=Actor.SYSTEM,
                action="run_directories_removed",
                details={"count": 1},
            )

        assert project_entry.investigation is None
        assert await store.audit_log() == [existing, project_entry]
        assert await store.audit_log("acme") == [existing]

    # Append-only triggers must remain intact after rebuilding audit_log.
    conn = sqlite3.connect(tmp_path / "vante.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM audit_log WHERE id = ?", (existing.id,))
    finally:
        conn.close()


def _build_v4_database(project_dir: Path) -> None:
    """Create a vante.db at schema version 4 with one usage row."""
    _build_v3_database(project_dir)
    sql = (
        resources.files("vante.store.migrations")
        .joinpath("0004_project_audit_entries.sql")
        .read_text(encoding="utf-8")
    )
    conn = sqlite3.connect(project_dir / "vante.db", isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 4")
        conn.execute(
            """
            INSERT INTO usage (
                recorded_at, investigation_id, lead_id, role, model, input_tokens, output_tokens
            )
            VALUES ('2026-01-01T00:04:00+00:00', 1, NULL, 'lead', 'anthropic:claude-x', 120, 0)
            """
        )
        conn.execute("COMMIT")
    finally:
        conn.close()


async def test_migrating_a_v4_database_keeps_usage_rows_and_allows_unknown_counts(
    tmp_path: Path,
) -> None:
    _build_v4_database(tmp_path)

    async with await Store.open(tmp_path) as store:
        [existing] = await store.list_usage("acme")
        assert existing.model == "anthropic:claude-x"
        assert existing.returned_model is None
        assert (existing.input_tokens, existing.output_tokens) == (120, 0)

        async with store.write() as tx:
            unknown = await tx.record_usage(
                "acme",
                TokenUsage(role="lead", model="local:m", input_tokens=None, output_tokens=None),
            )

        assert await store.list_usage("acme") == [existing, unknown]


def _build_v5_database(project_dir: Path) -> None:
    """Create a vante.db at schema version 5 with a proposed and a rejected claim."""
    _build_v4_database(project_dir)
    sql = (
        resources.files("vante.store.migrations")
        .joinpath("0005_usage_returned_model_unknown_counts.sql")
        .read_text(encoding="utf-8")
    )
    conn = sqlite3.connect(project_dir / "vante.db", isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        for statement in _statements(sql):
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 5")
        conn.execute(
            """
            INSERT INTO evidence (id, kind, investigation_id, recorded_at, description)
            VALUES (90, 'analyst_input', 1, '2026-01-01T00:05:00+00:00', 'Jane Doe works at Acme')
            """
        )
        for number, status, decided_at in (
            (40, "proposed", None),
            (41, "rejected", "2026-01-01T00:07:00+00:00"),
        ):
            conn.execute(
                """
                INSERT INTO claims (
                    id, status, confidence, rationale, proposed_at, decided_at,
                    asserts, type, value, attributes
                )
                VALUES (?, ?, 0.6, 'named on the team page', '2026-01-01T00:06:00+00:00', ?,
                        'entity', 'person', 'Jane Doe', '{}')
                """,
                (number, status, decided_at),
            )
            conn.execute("INSERT INTO claim_evidence VALUES (?, 90)", (number,))
        conn.execute("COMMIT")
    finally:
        conn.close()


async def test_reopening_a_v5_database_keeps_claims_and_marks_their_origin_unknown(
    tmp_path: Path,
) -> None:
    _build_v5_database(tmp_path)

    async with await Store.open(tmp_path) as store:
        assert all(claim.originating_investigation is None for claim in await store.claims())
        proposed = await store.get_claim(VanteId(IdKind.CLAIM, 40))
        rejected = await store.get_claim(VanteId(IdKind.CLAIM, 41))
        assert proposed.status is ClaimStatus.PROPOSED
        assert rejected.status is ClaimStatus.REJECTED
        assert proposed.evidence == (VanteId(IdKind.EVIDENCE, 90),)

        async with store.write() as tx:
            newer = await tx.propose_claim(
                NewClaim(
                    proposed.asserts,
                    confidence=0.7,
                    rationale="named on the about page",
                    evidence=[await tx.record_evidence(AnalystInput("acme", "about page"))],
                ),
                investigation="acme",
            )

        assert newer.originating_investigation == "acme"
        assert (await store.get_claim(proposed.id)).originating_investigation is None


async def test_existing_account_aliases_keep_citations_and_one_key(tmp_path: Path) -> None:
    _build_v1_database(tmp_path)
    with sqlite3.connect(tmp_path / "vante.db") as conn:
        conn.executemany(
            "INSERT INTO entities(id,type,value,normalized_key,attributes) "
            "VALUES (?,'account',?,?, '{}')",
            [(3, "X:Ab", "x:Ab"), (4, "Twitter:Ab", "twitter:Ab"), (5, "X.com:B", "x.com:B")],
        )
        conn.execute("INSERT INTO entity_evidence VALUES (3,1),(4,1),(5,1)")
    conn.close()
    async with await Store.open(tmp_path) as store:
        [account] = await store.find_entities(EntityType.ACCOUNT, "twitter:Ab")
        assert account.id == VanteId.parse("e3")
        assert await store.get_entity(VanteId.parse("e4")) == account
        assert account.evidence == (VanteId.parse("v1"),)
        [other] = await store.find_entities(EntityType.ACCOUNT, "X:B")
        assert other.normalized_key == "twitter:B"


async def test_adapter_runs_recorded_before_subjects_were_kept_have_none(tmp_path: Path) -> None:
    _build_v1_database(tmp_path)
    with sqlite3.connect(tmp_path / "vante.db") as conn:
        conn.execute(
            """
            INSERT INTO evidence (
                id, kind, investigation_id, recorded_at, adapter, adapter_version,
                contract_version, command, started_at, ended_at, egress, exit_status
            )
            VALUES (
                2, 'adapter_run', 1, '2026-01-01T00:03:00+00:00', 'dns', '0.1.0', '1.0',
                'dns 0.1.0 on e1 (domain:example.com)', '2026-01-01T00:02:00+00:00',
                '2026-01-01T00:02:01+00:00', 'direct', 0
            )
            """
        )
    conn.close()
    async with await Store.open(tmp_path) as store:
        run = (await store.get_evidence(VanteId.parse("v2"))).record

    assert isinstance(run, AdapterRun)
    assert run.subjects == ()
