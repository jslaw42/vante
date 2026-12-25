"""Leads the lead agent proposes: policy, scope, specialists and refusals."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn, install_model
from fake_registry import active_subfinder_registry, fixture_registry
from langchain_core.messages import ToolMessage
from lead_support import turn_setup

from vante.agents import chat_turn, open_checkpointer
from vante.config import AutoApprovePolicy, load_config
from vante.schema import Entity, EntityType, Scope, VanteId
from vante.specialists import AdapterEnvironment, Specialist, specialist_capabilities
from vante.store import Actor, AdapterRun, AnalystInput, LeadState, LeadTransition, NewLead, Store

pytestmark = pytest.mark.usefixtures("session_environment")


@pytest.fixture
def project(lead_project: Path) -> Path:
    return lead_project


async def test_propose_lead_creates_audited_lead_under_off_and_passive_policy_and_limits_tools(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Map example.com DNS and subdomains.",
                        },
                    ),
                ),
            ),
            "Proposed infra-mapper on e1.",
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Re-map example.com under passive auto-approve.",
                        },
                    ),
                ),
            ),
            "Proposed infra-mapper on e1.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    assert config.auto_approve is AutoApprovePolicy.OFF
    caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        # Turn 1: auto-approve off -> stays proposed, audited with actor=lead_agent.
        first = await chat_turn(
            turn_setup(store, checkpointer, config, caps), "Propose infra-mapper for example.com."
        )
        # Turn 2: auto-approve passive still requires analyst approval.
        passive = config.model_copy(update={"auto_approve": AutoApprovePolicy.PASSIVE})
        second = await chat_turn(
            turn_setup(store, checkpointer, passive, caps),
            "Propose it again with passive auto-approve.",
        )
        audit = await store.audit_log("acme")

    # Tool boundary: ONLY AgentTools queries, propose_lead and claim proposals.
    assert set(fake.calls[0].tool_names) == {
        "find_entities",
        "neighbors",
        "evidence_for",
        "read_artifact",
        "open_leads",
        "get_lead",
        "propose_lead",
        "propose_entity",
        "propose_relation",
    }

    assert len(first.proposed_leads) == 1
    proposed_off = first.proposed_leads[0]
    assert proposed_off.specialist == "infra-mapper"
    assert proposed_off.subjects == (VanteId.parse("e1"),)
    assert proposed_off.scope is Scope.PASSIVE
    assert proposed_off.proposed_by is Actor.LEAD_AGENT
    assert proposed_off.state is LeadState.PROPOSED
    assert proposed_off.depth == 0

    assert len(second.proposed_leads) == 1
    proposed_passive = second.proposed_leads[0]
    assert proposed_passive.proposed_by is Actor.LEAD_AGENT
    assert proposed_passive.state is LeadState.PROPOSED

    off_entries = [(e.actor, e.action) for e in audit if e.subject == proposed_off.id]
    assert off_entries == [(Actor.LEAD_AGENT, "lead_proposed")]
    passive_entries = [(e.actor, e.action) for e in audit if e.subject == proposed_passive.id]
    assert passive_entries == [
        (Actor.LEAD_AGENT, "lead_proposed"),
    ]


async def test_propose_lead_returns_tool_errors_for_invalid_specialist_or_subjects(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with await Store.open(project) as store:
        async with store.write() as tx:
            ev = await tx.record_evidence(
                AnalystInput(investigation="acme", description="add email")
            )
            email_entity = await tx.upsert_entity(
                Entity(type=EntityType.EMAIL, value="user@example.com"), evidence=ev
            )

        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall(
                            "propose_lead",
                            {
                                "specialist": "unknown-spec",
                                "subjects": ["e1"],
                                "rationale": "bad specialist",
                            },
                        ),
                        ScriptedCall(
                            "propose_lead",
                            {
                                "specialist": "infra-mapper",
                                "subjects": [str(email_entity.id)],
                                "rationale": "wrong type",
                            },
                        ),
                        ScriptedCall(
                            "propose_lead",
                            {
                                "specialist": "infra-mapper",
                                "subjects": ["e999"],
                                "rationale": "missing entity",
                            },
                        ),
                    ),
                ),
                "Handled refusals.",
            ]
        )
        install_model(monkeypatch, lambda *_: fake)
        reg = fixture_registry()
        containers = FakeContainerCli()
        config = load_config(
            project_dir=project, investigation_dir=project / "investigations" / "acme"
        )
        caps = await specialist_capabilities(AdapterEnvironment(config, reg, containers))

        async with open_checkpointer(project) as checkpointer:
            result = await chat_turn(
                turn_setup(store, checkpointer, config, caps), "Try invalid proposals."
            )

    assert result.reply == "Handled refusals."
    assert result.proposed_leads == ()
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 3
    assert "unknown-spec" in str(tool_msgs[0].content)
    assert "email" in str(tool_msgs[1].content).lower()
    assert "e999" in str(tool_msgs[2].content)


async def test_propose_lead_rejects_disabled_specialist_and_computes_hop_depth(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = fixture_registry()
    containers = FakeContainerCli()
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    disabled_spec = Specialist(
        name="email-recon",
        description="needs holehe which is unpinned",
        accepts=frozenset({EntityType.EMAIL}),
        adapters=("holehe",),
        prompt="Needs holehe.",
    )
    infra = Specialist(
        name="infra-mapper",
        description="maps DNS and subdomains",
        accepts=frozenset({EntityType.DOMAIN}),
        adapters=("dns", "subfinder"),
        prompt="Map infra.",
    )
    caps = await specialist_capabilities(
        AdapterEnvironment(config, reg, containers),
        specialists={infra.name: infra, disabled_spec.name: disabled_spec},
    )

    async with await Store.open(project) as store:
        # Create l1 (depth 0) with an adapter run v2 that produced entity e2.
        async with store.write() as tx:
            l1 = await tx.create_lead(
                "acme",
                NewLead(
                    "infra-mapper", [VanteId.parse("e1")], "seed lead", Actor.BLACKBOARD, depth=0
                ),
            )
            now = datetime.now(UTC)
            ev = await tx.record_evidence(
                AdapterRun(
                    investigation="acme",
                    adapter="dns",
                    adapter_version="1.0",
                    contract_version="1",
                    image_digest=None,
                    command="dns example.com",
                    started_at=now,
                    ended_at=now,
                    egress="direct",
                    endpoint="https://dns.quad9.net/dns-query",
                    exit_status=0,
                )
            )
            e2 = await tx.upsert_entity(
                Entity(type=EntityType.DOMAIN, value="sub.example.com"),
                evidence=ev,
            )
            await tx.transition_lead(l1.id, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            await tx.transition_lead(l1.id, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.add_lead_run(l1.id, ev)
            await tx.transition_lead(
                l1.id,
                LeadTransition(
                    LeadState.DONE, Actor.SYSTEM, result_summary="Found sub.example.com."
                ),
            )
            await tx.mark_lead_reported(l1.id)

        fake = ScriptedChatModel(
            script=[
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall(
                            "propose_lead",
                            {
                                "specialist": "email-recon",
                                "subjects": [str(e2.id)],
                                "rationale": "try disabled specialist",
                            },
                        ),
                    )
                ),
                ScriptedTurn(
                    tool_calls=(
                        ScriptedCall(
                            "propose_lead",
                            {
                                "specialist": "infra-mapper",
                                "subjects": [str(e2.id)],
                                "rationale": f"follow up on {e2.id}",
                            },
                        ),
                    )
                ),
                "Proposed infra-mapper on sub.example.com instead.",
            ]
        )
        install_model(monkeypatch, lambda *_: fake)

        async with open_checkpointer(project) as checkpointer:
            result = await chat_turn(
                turn_setup(store, checkpointer, config, caps), "Follow up on sub.example.com"
            )

    # First call was refused with a ToolMessage; second succeeded with depth = parent(0) + 1 = 1.
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "disabled" in str(tool_msgs[0].content).lower()
    assert len(result.proposed_leads) == 1
    assert result.proposed_leads[0].specialist == "infra-mapper"
    assert result.proposed_leads[0].depth == 1


@pytest.mark.parametrize("allow_active", [False, True])
async def test_propose_lead_under_on_holds_an_active_lead_even_when_permitted(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allow_active: bool
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {"specialist": "infra-mapper", "subjects": ["e1"], "rationale": "Scan."},
                    ),
                ),
            ),
            "Proposed.",
        ]
    )
    install_model(monkeypatch, lambda *_: fake)
    inv_dir = project / "investigations" / "acme"
    (inv_dir / "vante.toml").write_text(
        f'auto_approve = "on"\nallow_active = {str(allow_active).lower()}\n'
    )
    config = load_config(project_dir=project, investigation_dir=inv_dir)
    assert config.auto_approve is AutoApprovePolicy.ON
    caps = await specialist_capabilities(
        AdapterEnvironment(config, active_subfinder_registry(tmp_path), FakeContainerCli())
    )

    async with await Store.open(project) as store, open_checkpointer(project) as checkpointer:
        result = await chat_turn(
            turn_setup(store, checkpointer, config, caps), "Propose infra-mapper for example.com."
        )

    (lead,) = result.proposed_leads
    assert lead.scope is (Scope.ACTIVE if allow_active else Scope.PASSIVE)
    assert lead.state is LeadState.PROPOSED
    tool_reply = next(m for m in fake.calls[1].messages if isinstance(m, ToolMessage))
    payload = json.loads(str(tool_reply.content))
    if allow_active:
        assert "held" not in payload
    else:
        assert "allow_active = true" in payload["left_off"]
