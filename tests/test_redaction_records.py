"""The store redacts what it writes: evidence, claims, leads, usage, audit log (ADR-0014)."""

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

# ruff: noqa: S105 -- all keys in these tests are deliberately fake.

from pathlib import Path

from vante.config import load_config
from vante.redaction import Redactor, configure_redactor
from vante.store import LeadTransition, NewClaim, NewLead, TokenUsage


async def test_store_redacts_evidence_entities_relations_and_claims_on_write(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from vante.schema import Entity, EntityType, RelationType
    from vante.store import AdapterRun, AnalystInput, Relation, Store

    secret = "shodan-store-secret-99"
    short = "tiny123"
    redactor = Redactor({"keys.shodan": secret, "keys.short": short})
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev_input = await tx.record_evidence(
                AnalystInput("case-1", f"seed using {secret} and {short}")
            )
            ev_run = await tx.record_evidence(
                AdapterRun(
                    investigation="case-1",
                    adapter="shodan",
                    adapter_version="0.1.0",
                    contract_version="1",
                    image_digest=None,
                    command=f"shodan-adapter --key {secret} --short {short}",
                    started_at=now,
                    ended_at=now,
                    egress=f"proxy://user:{secret}@proxy.example:3128",
                    endpoint=f"https://api.shodan.io/host?key={secret}",
                    exit_status=0,
                )
            )
            domain = await tx.upsert_entity(
                Entity(
                    type=EntityType.DOMAIN,
                    value="example.com",
                    attributes={
                        "raw_header": f"Bearer {secret}",
                        f"key_{secret}": {"nested": [secret, short]},
                    },
                ),
                evidence=ev_run,
            )
            ip = await tx.upsert_entity(
                Entity(type=EntityType.IP, value="192.0.2.10"),
                evidence=ev_run,
            )
            url = await tx.upsert_entity(
                Entity(
                    type=EntityType.URL,
                    value=f"https://api.shodan.io/host?key={secret}",
                    attributes={"note": secret},
                ),
                evidence=ev_run,
            )
            rel = await tx.upsert_relation(
                Relation(
                    type=RelationType.RESOLVES_TO,
                    source=domain.id,
                    target=ip.id,
                    attributes={"via": secret, "short": short},
                ),
                evidence=ev_run,
            )
            claim = await tx.propose_claim(
                NewClaim(
                    Entity(
                        type=EntityType.DOCUMENT,
                        value=f"Report for {secret}",
                        attributes={"excerpt": secret},
                    ),
                    0.8,
                    f"matched token {secret} ({short})",
                    [ev_input],
                ),
                investigation="case-1",
            )
            confirmed = await tx.confirm_claim(
                claim.id,
                investigation="case-1",
                note=f"verified with {secret}",
            )

        stored_input = await store.get_evidence(ev_input)
        assert isinstance(stored_input.record, AnalystInput)
        assert stored_input.record.description == "seed using [REDACTED:keys.shodan] and tiny123"

        stored_run = await store.get_evidence(ev_run)
        assert isinstance(stored_run.record, AdapterRun)
        assert (
            stored_run.record.command
            == "shodan-adapter --key [REDACTED:keys.shodan] --short tiny123"
        )
        assert stored_run.record.egress == "proxy://user:[REDACTED:keys.shodan]@proxy.example:3128"
        assert stored_run.record.endpoint == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"

        assert domain.attributes == {
            "raw_header": "Bearer [REDACTED:keys.shodan]",
            "key_[REDACTED:keys.shodan]": {"nested": ["[REDACTED:keys.shodan]", "tiny123"]},
        }
        assert url.value == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"
        assert url.normalized_key == "https://api.shodan.io/host?key=[REDACTED:keys.shodan]"
        assert rel.attributes == {"via": "[REDACTED:keys.shodan]", "short": "tiny123"}

        assert isinstance(confirmed.asserts, Entity)
        assert confirmed.asserts.value == "Report for [REDACTED:keys.shodan]"
        assert confirmed.asserts.attributes == {"excerpt": "[REDACTED:keys.shodan]"}
        assert confirmed.rationale == "matched token [REDACTED:keys.shodan] (tiny123)"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_artifacts_hash_redacted_text_and_binary_content(
    tmp_path: Path,
) -> None:
    import hashlib

    from vante.store import Store

    secret = "shodan-artifact-key-88"
    short = "abc1234"
    redactor = Redactor({"keys.shodan": secret, "keys.short": short})
    expected_text = b'{"token": "[REDACTED:keys.shodan]", "short": "abc1234"}\n'
    expected_sha = hashlib.sha256(expected_text).hexdigest()

    src_text = tmp_path / "raw.json"
    src_text.write_bytes(f'{{"token": "{secret}", "short": "{short}"}}\n'.encode())
    binary_bytes = b"\x89PNG\r\n\x1a\n\xff\xfe" + secret.encode("utf-8")
    src_binary = tmp_path / "capture.png"
    src_binary.write_bytes(binary_bytes)

    project = tmp_path / "project"
    project.mkdir()

    async with await Store.open(project, redactor=redactor) as store:
        sha_from_bytes = await store.put_artifact(src_text.read_bytes())
        sha_from_file = await store.put_artifact_file(src_text)
        sha_bin_bytes = await store.put_artifact(binary_bytes)
        sha_bin_file = await store.put_artifact_file(src_binary)

        assert sha_from_bytes == expected_sha
        assert sha_from_file == expected_sha
        assert store.artifact_path(expected_sha).read_bytes() == expected_text
        assert secret.encode("utf-8") not in store.artifact_path(expected_sha).read_bytes()

        safe_binary = binary_bytes.replace(secret.encode(), b"[REDACTED:keys.shodan]")
        expected_bin_sha = hashlib.sha256(safe_binary).hexdigest()
        assert sha_bin_bytes == expected_bin_sha
        assert sha_bin_file == expected_bin_sha
        assert store.artifact_path(expected_bin_sha).read_bytes() == safe_binary


async def test_store_uses_process_redactor_by_default(tmp_path: Path) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import AnalystInput, Store

    secret = "shodan-process-default-99"
    config = load_config(
        env={
            "XDG_CONFIG_HOME": str(tmp_path / "xdg"),
            "VANTE_KEYS__SHODAN": secret,
        }
    )
    configure_redactor(config)
    project = tmp_path / "project"
    project.mkdir()

    async with await Store.open(project) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", f"note {secret}"))
            entity = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com", attributes={"k": secret}),
                evidence=ev,
            )

        assert entity.attributes == {"k": "[REDACTED:keys.shodan]"}

    assert (project / "vante.db").is_file()
    for db_file in project.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_investigation_purpose_and_brief_on_write(tmp_path: Path) -> None:
    from vante.store import Store

    secret = "shodan-brief-secret-77"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            created = await tx.add_investigation("case-1", purpose=f"why {secret} tiny123")
            briefed = await tx.set_brief("case-1", f"so far: key {secret} leaked")

        assert created.purpose == "why [REDACTED:keys.shodan] tiny123"
        assert briefed.brief == "so far: key [REDACTED:keys.shodan] leaked"
        stored = await store.get_investigation("case-1")
        assert stored.purpose == "why [REDACTED:keys.shodan] tiny123"
        assert stored.brief == "so far: key [REDACTED:keys.shodan] leaked"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_lead_rationale_report_error_and_their_audit_entries(
    tmp_path: Path,
) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import Actor, AnalystInput, LeadState, Store

    secret = "shodan-lead-secret-55"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", "seed"))
            domain = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com"), evidence=ev
            )
            done = await tx.create_lead(
                "case-1",
                NewLead("infra", [domain.id], f"try key {secret} (tiny123)", Actor.LEAD_AGENT),
            )
            failed = await tx.create_lead(
                "case-1", NewLead("infra", [domain.id], "second pass", Actor.LEAD_AGENT)
            )
            for lead in (done.id, failed.id):
                await tx.transition_lead(lead, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
                await tx.transition_lead(lead, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.transition_lead(
                done.id,
                LeadTransition(
                    LeadState.DONE,
                    Actor.SYSTEM,
                    result_summary=f"found {secret} in banner",
                    details={"echo": [secret, "tiny123"]},
                ),
            )
            await tx.transition_lead(
                failed.id,
                LeadTransition(
                    LeadState.FAILED,
                    Actor.SYSTEM,
                    error=f"401 for https://api.shodan.io/?key={secret}",
                ),
            )

        stored_done = await store.get_lead(done.id)
        assert stored_done.rationale == f"try key {redacted} (tiny123)"
        assert stored_done.result_summary == f"found {redacted} in banner"
        stored_failed = await store.get_lead(failed.id)
        assert stored_failed.error == f"401 for https://api.shodan.io/?key={redacted}"

        details = {entry.action: entry.details for entry in await store.audit_log("case-1")}
        assert details["lead_done"]["result_summary"] == f"found {redacted} in banner"
        assert details["lead_done"]["echo"] == [redacted, "tiny123"]
        assert details["lead_failed"]["error"] == f"401 for https://api.shodan.io/?key={redacted}"

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_appended_audit_details(tmp_path: Path) -> None:
    from vante.store import Actor, Store

    secret = "shodan-audit-secret-33"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret, "keys.short": "tiny123"})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            appended = await tx.append_audit(
                "case-1",
                actor=Actor.ANALYST,
                action="note",
                details={"text": f"pasted {secret}", f"k_{secret}": {"short": "tiny123"}},
            )

        expected = {"text": f"pasted {redacted}", f"k_{redacted}": {"short": "tiny123"}}
        assert appended.details == expected
        (stored,) = await store.audit_log("case-1")
        assert stored.details == expected

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()


async def test_store_redacts_lead_specialist_audit_action_and_usage_role_and_model(
    tmp_path: Path,
) -> None:
    from vante.schema import Entity, EntityType
    from vante.store import Actor, AnalystInput, Store

    secret = "shodan-names-secret-66"
    redacted = "[REDACTED:keys.shodan]"
    redactor = Redactor({"keys.shodan": secret})

    async with await Store.open(tmp_path, redactor=redactor) as store:
        async with store.write() as tx:
            await tx.add_investigation("case-1")
            ev = await tx.record_evidence(AnalystInput("case-1", "seed"))
            domain = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="example.com"), evidence=ev
            )
            lead = await tx.create_lead(
                "case-1",
                # An LLM proposal names the specialist.
                NewLead(f"infra-{secret}", [domain.id], "check the host", Actor.LEAD_AGENT),
            )
            await tx.append_audit("case-1", actor=Actor.SYSTEM, action=f"note {secret}")
            usage = await tx.record_usage(
                "case-1",
                TokenUsage(
                    role=f"lead {secret}",
                    model=f"anthropic:{secret}",
                    input_tokens=1,
                    output_tokens=2,
                ),
                lead=lead.id,
            )

        assert lead.specialist == f"infra-{redacted}"
        assert (await store.get_lead(lead.id)).specialist == f"infra-{redacted}"
        entries = await store.audit_log("case-1")
        proposed = next(entry for entry in entries if entry.action == "lead_proposed")
        assert proposed.details["specialist"] == f"infra-{redacted}"
        assert f"note {redacted}" in {entry.action for entry in entries}
        assert (usage.role, usage.model) == (f"lead {redacted}", f"anthropic:{redacted}")
        (stored_usage,) = await store.list_usage("case-1")
        assert (stored_usage.role, stored_usage.model) == (usage.role, usage.model)

    for db_file in tmp_path.glob("vante.db*"):
        assert secret.encode("utf-8") not in db_file.read_bytes()
