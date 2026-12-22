"""The lead agent proposes evidence-backed claims during an ordinary chat turn (M4, #141)."""

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from langchain_core.messages import AIMessage, ToolMessage

from vante import llm
from vante.adapters.registry import load_registry
from vante.agents import ChatTurnResult, chat_turn, investigation_thread_id, open_checkpointer
from vante.agents.claims import ClaimProposals
from vante.config import Config, load_config
from vante.project import init_project, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.specialists import SpecialistCapabilities, specialist_capabilities
from vante.store import AnalystInput, ClaimStatus, EvidenceKind, Relation, Store

REGISTRY_FIXTURES = Path(__file__).parent / "fixtures" / "registry"
MESSAGE = "Jane Doe works at Acme"


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)


@pytest.fixture
async def project(tmp_path: Path) -> Path:
    directory = await init_project(tmp_path / "case")
    await new_investigation(directory, "acme", ["domain:example.com"])
    return directory


async def setup(project: Path) -> tuple[Config, tuple[SpecialistCapabilities, ...]]:
    config = load_config(project_dir=project, investigation_dir=project / "investigations" / "acme")
    registry = load_registry(
        adapters_dir=REGISTRY_FIXTURES / "adapters", lock=REGISTRY_FIXTURES / "images.lock"
    )
    return config, await specialist_capabilities(config, registry, FakeContainerCli())


def script(monkeypatch: pytest.MonkeyPatch, *turns: ScriptedTurn | str) -> ScriptedChatModel:
    fake = ScriptedChatModel(script=list(turns))
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    return fake


async def chat(store: Store, project: Path, text: str) -> ChatTurnResult:
    config, caps = await setup(project)
    async with open_checkpointer(project) as checkpointer:
        return await chat_turn(
            store=store,
            investigation="acme",
            text=text,
            capabilities=caps,
            config=config,
            checkpointer=checkpointer,
        )


def entity(type_: str, value: str, **extra: Any) -> ScriptedCall:
    call_id = extra.pop("id", None)
    args = {
        "type": type_,
        "value": value,
        "confidence": 0.9,
        "rationale": "the analyst said so",
        "cites_message": True,
    }
    return ScriptedCall("propose_entity", args | extra, id=call_id)


def relation(source: str, type_: str, target: str, **extra: Any) -> ScriptedCall:
    args = {
        "source": source,
        "type": type_,
        "target": target,
        "confidence": 0.7,
        "rationale": "the analyst said so",
        "cites_message": True,
    }
    return ScriptedCall("propose_relation", args | extra)


def tool_results(fake: ScriptedChatModel, call: int) -> list[str]:
    return [str(m.content) for m in fake.calls[call].messages if isinstance(m, ToolMessage)]


async def test_one_message_yields_two_entity_claims_and_a_relation_on_one_analyst_input(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = script(
        monkeypatch,
        ScriptedTurn(tool_calls=(entity("person", "Jane Doe"),)),
        ScriptedTurn(tool_calls=(entity("organization", "Acme"),)),
        ScriptedTurn(tool_calls=(relation("c1", "employed_by", "c2"),)),
        "Proposed c1, c2 and c3 for your review.",
    )

    async with await Store.open(project) as store:
        evidence_before = await store.list_evidence()
        result = await chat(store, project, MESSAGE)
        claims = await store.claims()
        evidence_after = await store.list_evidence()
        seeds = await store.seeds("acme")
        leads = await store.list_leads("acme")

    assert len(fake.calls) == 4  # the normal turn only: no separate extraction call
    message = evidence_after[-1]
    assert evidence_after[:-1] == evidence_before
    assert message.record == AnalystInput("acme", MESSAGE)
    assert [c.id for c in result.proposed_claims] == [VanteId.parse(i) for i in ("c1", "c2", "c3")]
    assert [c.asserts for c in claims] == [
        Entity(type=EntityType.PERSON, value="Jane Doe"),
        Entity(type=EntityType.ORGANIZATION, value="Acme"),
        Relation(RelationType.EMPLOYED_BY, VanteId.parse("c1"), VanteId.parse("c2")),
    ]
    for claim in claims:
        assert claim.status is ClaimStatus.PROPOSED
        assert claim.evidence == (message.id,)
        assert claim.originating_investigation == "acme"
        assert claim.rationale == "the analyst said so"
    assert [c.confidence for c in claims] == [0.9, 0.9, 0.7]
    # Proposing never seeds or starts work.
    assert [s.value for s in seeds] == ["example.com"]
    assert leads == []
    assert json.loads(tool_results(fake, 1)[0]) == {
        "claim": "c1",
        "status": "proposed",
        "asserts": "person: Jane Doe",
    }
    assert json.loads(tool_results(fake, 2)[-1])["claim"] == "c2"
    assert json.loads(tool_results(fake, 3)[-1]) == {
        "claim": "c3",
        "status": "proposed",
        "asserts": "c1 -[employed_by]-> c2",
    }
    assert message.kind is EvidenceKind.ANALYST_INPUT


async def test_a_message_that_supports_no_claim_stores_no_evidence(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script(monkeypatch, "Noted.")

    async with await Store.open(project) as store:
        before = await store.list_evidence()
        result = await chat(store, project, MESSAGE)
        after = await store.list_evidence()

    assert after == before
    assert result.proposed_claims == ()


async def test_an_inference_rests_on_existing_evidence_alone(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = script(
        monkeypatch,
        ScriptedTurn(
            tool_calls=(entity("person", "Jane Doe", evidence=["v1"], cites_message=False),)
        ),
        "Inferred c1 from v1.",
    )

    async with await Store.open(project) as store:
        before = await store.list_evidence()
        result = await chat(store, project, "Who might run example.com?")
        after = await store.list_evidence()

    assert after == before
    (claim,) = result.proposed_claims
    assert claim.evidence == (VanteId.parse("v1"),)
    assert json.loads(tool_results(fake, 1)[0])["claim"] == "c1"


async def test_an_existing_hard_identifier_is_reused_not_claimed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = script(
        monkeypatch,
        ScriptedTurn(tool_calls=(entity("domain", "Example.COM"), entity("person", "Jane Doe"))),
        ScriptedTurn(tool_calls=(relation("c1", "owns", "e1"),)),
        "Jane may own e1.",
    )

    async with await Store.open(project) as store:
        result = await chat(store, project, "Jane Doe owns example.com")
        claims = await store.claims()

    assert json.loads(tool_results(fake, 1)[0]) == {
        "entity": "e1",
        "asserts": "domain: example.com",
    }
    assert [c.asserts for c in claims] == [
        Entity(type=EntityType.PERSON, value="Jane Doe"),
        Relation(RelationType.OWNS, VanteId.parse("c1"), VanteId.parse("e1")),
    ]
    assert [c.id for c in result.proposed_claims] == [c.id for c in claims]


async def test_a_relation_that_is_already_a_fact_is_reused_not_claimed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with await Store.open(project) as store:
        async with store.write() as tx:
            said = await tx.record_evidence(AnalystInput("acme", "known"))
            ip = await tx.upsert_entity(
                Entity(type=EntityType.IP, value="192.0.2.1"), evidence=said
            )
            await tx.upsert_relation(
                Relation(RelationType.RESOLVES_TO, VanteId.parse("e1"), ip.id), evidence=said
            )
        fake = script(
            monkeypatch,
            ScriptedTurn(tool_calls=(relation("e1", "resolves_to", str(ip.id)),)),
            "Already known.",
        )
        result = await chat(store, project, "example.com resolves to 192.0.2.1")
        claims = await store.claims()

    assert claims == []
    assert result.proposed_claims == ()
    assert json.loads(tool_results(fake, 1)[0]) == {"relation": f"e1 -[resolves_to]-> {ip.id}"}


@pytest.mark.parametrize(
    ("call", "problem"),
    [
        (entity("domain", "example.com", evidence=["v999"]), "v999"),
        (entity("domain", "example.com", cites_message=False), "cite"),
        (entity("domain", "example.com", rationale="   "), "rationale"),
        (entity("email", "not an email"), "invalid email"),
        (entity("person", "Jane Doe", cites_message=False), "cite"),
        (entity("person", "Jane Doe", evidence=["v999"]), "v999"),
        (entity("person", "Jane Doe", evidence=["e1"]), "not an evidence ID"),
        (entity("person", "Jane Doe", rationale="   "), "rationale"),
        (relation("e1", "employed_by", "e999"), "e999"),
        (relation("e1", "employed_by", "c999"), "c999"),
        (relation("e1", "employed_by", f"c{10**30}"), f"no claim c{10**30}"),
        (
            relation("e1", "employed_by", "l1"),
            "'l1' is not an entity ID or claim ID; entity IDs look like e42, claim IDs look like "
            "c7 (the claim must assert an entity)",
        ),
        (relation("e1", "employed_by", "e1"), "not allowed"),
    ],
)
async def test_an_invalid_proposal_returns_an_error_and_writes_nothing(
    project: Path, monkeypatch: pytest.MonkeyPatch, call: ScriptedCall, problem: str
) -> None:
    fake = script(monkeypatch, ScriptedTurn(tool_calls=(call,)), "Sorry.")

    async with await Store.open(project) as store:
        before = (await store.snapshot(), await store.claims())
        result = await chat(store, project, MESSAGE)
        after = (await store.snapshot(), await store.claims())

    (error,) = tool_results(fake, 1)
    assert problem in error
    assert result.proposed_claims == ()
    assert after == before


@pytest.mark.parametrize(
    "call",
    [
        entity("person", "Jane Doe", confidence=1.5),
        entity("planet", "Mars"),
        relation("e1", "likes", "e1"),
    ],
)
async def test_an_out_of_vocabulary_proposal_is_corrected_before_anything_runs(
    project: Path, monkeypatch: pytest.MonkeyPatch, call: ScriptedCall
) -> None:
    fake = script(monkeypatch, ScriptedTurn(tool_calls=(call,)), "Sorry.")

    async with await Store.open(project) as store:
        before = await store.list_evidence()
        result = await chat(store, project, MESSAGE)
        after = await store.list_evidence()
        claims = await store.claims()

    assert "not run" in tool_results(fake, 1)[0]
    assert (after, claims, result.proposed_claims) == (before, [], ())


async def test_reused_tool_call_ids_never_collide_across_replies_or_messages(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script(
        monkeypatch,
        ScriptedTurn(tool_calls=(entity("person", "Jane Doe", id="call_0"),)),
        ScriptedTurn(tool_calls=(entity("organization", "Acme", id="call_0"),)),
        "Proposed c1 and c2.",
        ScriptedTurn(tool_calls=(entity("person", "Jane Doe", id="call_0"),)),
        "Proposed c3.",
    )

    async with await Store.open(project) as store:
        first = await chat(store, project, MESSAGE)
        second = await chat(store, project, "Another Jane Doe works at Globex")
        evidence = await store.list_evidence(kind=EvidenceKind.ANALYST_INPUT)

    messages = evidence[-2:]
    assert [e.record for e in messages] == [
        AnalystInput("acme", MESSAGE),
        AnalystInput("acme", "Another Jane Doe works at Globex"),
    ]
    assert [(str(c.id), c.evidence) for c in first.proposed_claims] == [
        ("c1", (messages[0].id,)),
        ("c2", (messages[0].id,)),
    ]
    # A namesake in a new message is a claim of its own, on that message.
    assert [(str(c.id), c.evidence) for c in second.proposed_claims] == [("c3", (messages[1].id,))]


async def test_redacts_the_stored_message_and_tool_errors(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-ant-prompt-secret-9876543210"  # noqa: S105
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", secret)
    fake = script(
        monkeypatch,
        ScriptedTurn(
            tool_calls=(
                entity("person", "Jane Doe"),
                entity("person", "Jane Doe", evidence=[f"v-{secret}"]),
            )
        ),
        "Done.",
    )

    async with await Store.open(project) as store:
        result = await chat(store, project, f"Jane Doe uses the key {secret}")
        (claim,) = result.proposed_claims
        (message,) = [await store.get_evidence(e) for e in claim.evidence]

    assert isinstance(message.record, AnalystInput)
    assert secret not in message.record.description
    assert "[REDACTED:providers.gateway.api_key]" in message.record.description
    for content in tool_results(fake, 1):
        assert secret not in content


async def test_replaying_a_reply_from_its_checkpoint_returns_the_original_claims(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tool node run again on the checkpointed thread reuses the message's evidence and gets
    its original claims back, even once decided and even when a fact now matches one."""
    script(
        monkeypatch,
        ScriptedTurn(
            tool_calls=(
                entity("email", "jane@acme.example", id="call_0"),
                entity("person", "Jane Doe", id="call_1"),
            )
        ),
        "Proposed c1 and c2.",
    )

    async with await Store.open(project) as store:
        result = await chat(store, project, "Jane Doe writes from jane@acme.example")
        by_type = {c.asserts.type: c for c in result.proposed_claims}
        email, jane = by_type[EntityType.EMAIL], by_type[EntityType.PERSON]
        async with store.write() as tx:
            await tx.confirm_claim(email.id, investigation="acme")
            await tx.reject_claim(jane.id, investigation="acme")
        evidence = await store.list_evidence()

        async with open_checkpointer(project) as checkpointer:
            history = [
                state
                async for state in checkpointer.alist(
                    {"configurable": {"thread_id": investigation_thread_id("acme")}}
                )
            ]
        thread = next(
            messages
            for messages in (c.checkpoint["channel_values"].get("messages", []) for c in history)
            if messages and isinstance(messages[-1], AIMessage) and messages[-1].tool_calls
        )
        announced: list[str] = []
        replay = ClaimProposals(store, "acme", on_new=lambda c: announced.append(str(c.id)))
        replay.follow(thread)
        tools = {tool.name: tool for tool in replay.tools()}
        answers = [
            await tools[call["name"]].ainvoke({**call, "type": "tool_call"})
            for call in thread[-1].tool_calls
        ]
        claims = await store.claims()
        evidence_after = await store.list_evidence()

    assert [json.loads(str(a.content)) for a in answers] == [
        {"claim": str(email.id), "status": "confirmed", "asserts": "email: jane@acme.example"},
        {"claim": str(jane.id), "status": "rejected", "asserts": "person: Jane Doe"},
    ]
    assert {c.id for c in replay.proposed} == {email.id, jane.id}
    assert announced == []
    assert len(claims) == 2
    assert evidence_after == evidence


async def test_only_genuinely_new_claims_are_announced_once_each(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equivalent proposals in a later reply and a decided claim coming back are no news."""
    inferred = entity("email", "jane@acme.example", evidence=["v1"], cites_message=False)
    stated = entity("email", "jd@acme.example")
    script(
        monkeypatch,
        ScriptedTurn(tool_calls=(inferred,)),
        "Proposed c1.",
        ScriptedTurn(tool_calls=(stated,)),
        ScriptedTurn(tool_calls=(inferred, stated)),
        "Proposed c2.",
    )
    announced: list[str] = []

    async with await Store.open(project) as store:
        first = await chat(store, project, "Who writes from example.com?")
        async with store.write() as tx:
            await tx.reject_claim(first.proposed_claims[0].id, investigation="acme")
        config, caps = await setup(project)
        async with open_checkpointer(project) as checkpointer:
            second = await chat_turn(
                store=store,
                investigation="acme",
                text=MESSAGE,
                capabilities=caps,
                config=config,
                checkpointer=checkpointer,
                on_claim=lambda claim: announced.append(str(claim.id)),
            )

    # The rejected c1 comes back unchanged, and repeating the statement returns c2 again.
    assert [str(c.id) for c in second.proposed_claims] == ["c2", "c1"]
    assert announced == ["c2"]


async def test_next_turn_reports_new_claim_decisions_once_across_reopens(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = script(
        monkeypatch,
        ScriptedTurn(tool_calls=(entity("organization", "Acme"),)),
        ScriptedTurn(tool_calls=(entity("person", "Jane Doe"),)),
        "Two proposals.",
        "I see the decisions.",
        "No changes.",
    )
    async with await Store.open(project) as store:
        result = await chat(store, project, MESSAGE)
        org, person = result.proposed_claims
        async with store.write() as tx:
            await tx.confirm_claim(org.id, investigation="acme")
            await tx.reject_claim(person.id, investigation="acme")
        await chat(store, project, "What changed?")
        await chat(store, project, "Anything else?")

    notice = str(fake.calls[3].messages[0].content)
    assert "c1 confirmed as e2" in notice
    assert "c2 rejected" in notice
    assert "c1 confirmed" not in str(fake.calls[4].messages[0].content)
