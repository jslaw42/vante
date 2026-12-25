"""Lead approval and usage in a project with two investigations.

Each test goes through the session and the store, with scripted model replies and fake
adapters. pytest-socket blocks the network, so a call that slips past a block fails loudly
instead of leaving the machine.
"""

import asyncio
from pathlib import Path

import pytest
from end_to_end_support import Until
from fake_llm import FAKE_LEAD, GatedModel, ScriptedCall, ScriptedChatModel, ScriptedTurn, models
from fake_registry import active_subfinder_registry
from session_support import row, sections, table_rows
from two_investigations_support import Fakes, person, session, two_investigations

from vante.adapters.registry import Registry
from vante.project import INVESTIGATIONS_DIR
from vante.store import Actor, LeadState, Store

pytestmark = pytest.mark.usefixtures("session_environment")


def finishing(leads: int) -> ScriptedChatModel:
    finish = ScriptedTurn(tool_calls=(ScriptedCall("finish", {"report": "Nothing new."}),))
    return ScriptedChatModel(script=[finish] * leads)


async def leads_by_subject(project: Path, investigation: str) -> dict[str, tuple[str, LeadState]]:
    """Each lead of `investigation` as `subject value -> (lead ID, state)`."""
    async with await Store.open(project) as store:
        result: dict[str, tuple[str, LeadState]] = {}
        for lead in await store.list_leads(investigation):
            (subject,) = lead.subjects
            result[(await store.get_entity(subject)).value] = (str(lead.id), lead.state)
        return result


async def _resume_once_the_specialist_became_active(
    project: Path, monkeypatch: pytest.MonkeyPatch, chat: ScriptedChatModel, widened: Registry
) -> None:
    # Quit while an auto-approved lead runs, then resume once infra-mapper has become active:
    # the lead is held for review before anything calls out.
    started = asyncio.Event()
    models(monkeypatch, GatedModel(script=[], started=started), chat)
    gated = await session(
        project,
        "acme",
        "/auto passive\n/seed domain:h.example\n",
        until=Until(started=started),  # Approval alone does not mean the specialist has started.
    )
    assert "1 job is still running" in gated.out
    (held_id, left) = (await leads_by_subject(project, "acme"))["h.example"]
    assert left is LeadState.APPROVED
    (project / INVESTIGATIONS_DIR / "acme" / "vante.toml").write_text("allow_active = true\n")
    nothing = ScriptedChatModel(script=[])
    models(monkeypatch, nothing, chat)
    resumed = await session(
        project,
        "acme",
        "/auto\n",
        ("held for review", ""),
        fakes=Fakes(registry=widened),
    )
    assert f"Lead {held_id} held for review: specialist 'infra-mapper' widened" in resumed.out
    assert "Auto-approve policy: off" in resumed.out  # the earlier change was for that session
    assert (await leads_by_subject(project, "acme"))["h.example"][1] is LeadState.PROPOSED
    assert nothing.calls == []
    assert resumed.containers.runs == []


async def test_auto_approval_follows_policy_and_scope_and_blocked_work_calls_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await two_investigations(tmp_path)
    (project / INVESTIGATIONS_DIR / "beta" / "vante.toml").write_text("allow_active = true\n")
    chat = ScriptedChatModel(script=["Noted."] * 20)
    widened = active_subfinder_registry(tmp_path)  # infra-mapper's subfinder became active

    # acme is passive: infra-mapper is passive too, so passive and on approve it.
    specialist = finishing(2)
    models(monkeypatch, specialist, chat)
    passive = await session(
        project,
        "acme",
        "/auto\n/seed domain:a.example\n/auto passive\n/leads\n/seed domain:b.example\n"
        "/auto on\n/seed domain:c.example\n",
        until=Until(finished=2),
    )
    acme = await leads_by_subject(project, "acme")
    assert "Auto-approve policy: off" in passive.out
    assert acme["example.com"][1] is LeadState.PROPOSED  # the backlog stays as it was
    assert acme["a.example"][1] is LeadState.PROPOSED
    assert acme["b.example"][1] is LeadState.DONE
    assert acme["c.example"][1] is LeadState.DONE
    assert f"Proposed {acme['a.example'][0]} (infra-mapper)" in passive.out
    assert f"Auto-approved {acme['b.example'][0]} (infra-mapper)" in passive.out
    assert f"Auto-approved {acme['c.example'][0]} (infra-mapper)" in passive.out
    assert len(specialist.calls) == 2

    # beta permits active work, and infra-mapper is now active: only on approves it.
    specialist = finishing(1)
    models(monkeypatch, specialist, chat)
    active = await session(
        project,
        "beta",
        "/auto\n/seed domain:d.example\n/auto passive\n/seed domain:e.example\n"
        "/auto on\n/seed domain:f.example\n",
        fakes=Fakes(registry=widened),
        until=Until(finished=1),
    )
    beta = await leads_by_subject(project, "beta")
    assert "Auto-approve policy: off (this session)" in active.out
    assert "investigation scope (active (allow_active = true" in active.out
    assert beta["d.example"][1] is LeadState.PROPOSED
    assert beta["e.example"][1] is LeadState.PROPOSED
    assert beta["f.example"][1] is LeadState.DONE
    assert len(specialist.calls) == 1

    # ADR-0033 leaves subfinder off, so DNS can still run in acme.
    passive_only = finishing(3)
    models(monkeypatch, passive_only, chat)
    filtered = await session(
        project,
        "acme",
        f"/auto on\n/seed domain:g.example\n/approve {acme['a.example'][0]}\n"
        "/run infra-mapper e1\n/leads\n/status\n",
        fakes=Fakes(registry=widened),
        until=Until(finished=3),
    )
    assert "subfinder on" in filtered.out
    assert "Investigation scope: passive" in filtered.out
    assert (await leads_by_subject(project, "acme"))["g.example"][1] is LeadState.DONE
    assert len(passive_only.calls) == 3
    assert filtered.containers.runs == []

    await _resume_once_the_specialist_became_active(project, monkeypatch, chat, widened)

    async with await Store.open(project) as store:
        audit = await store.audit_log()
    auto = [
        (e.investigation, e.details.get("policy")) for e in audit if e.actor is Actor.AUTO_APPROVE
    ]
    assert auto == [
        ("acme", "passive"),
        ("acme", "on"),
        ("beta", "on"),
        ("acme", "on"),
        ("acme", "passive"),
    ]


async def test_usage_adds_up_across_sessions_and_reads_offline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = await two_investigations(tmp_path)

    # First session: a chat turn that also proposes a claim, then l1 runs with a specialist
    # whose provider reports no usage, and the lead agent reports on it.
    lead = ScriptedChatModel(
        script=[
            ScriptedTurn(tool_calls=(person("Jane Doe"),), input_tokens=100, output_tokens=20),
            ScriptedTurn("Proposed c1.", input_tokens=120, output_tokens=10),
            ScriptedTurn("l1 found nothing new.", input_tokens=50, output_tokens=5),
            ScriptedTurn("Brief.", input_tokens=40, output_tokens=4),
        ]
    )
    finish = ScriptedCall("finish", {"report": "Nothing new."})
    specialist = ScriptedChatModel(
        script=[ScriptedTurn(tool_calls=(finish,), input_tokens=None, output_tokens=None)]
    )
    models(monkeypatch, specialist, lead)
    await session(
        project,
        "acme",
        "Jane Doe runs example.com\n",
        ("Proposed c1.", "/approve l1\n"),
        ("l1 found nothing new.", ""),
        until=Until(finished=1),
    )
    assert lead.exhausted

    # Second session: a provider that reports neither counts nor its model.
    silent = ScriptedChatModel(
        model_name=None, script=[ScriptedTurn("Hello.", input_tokens=None, output_tokens=None)]
    )
    models(monkeypatch, silent, silent)
    await session(project, "acme", "Hi\n", ("Hello.", ""))
    # A reported zero from a third session remains distinct from missing usage.
    zero = ScriptedChatModel(
        model_name="zero-model", script=[ScriptedTurn("Zero.", input_tokens=0, output_tokens=0)]
    )
    models(monkeypatch, zero, zero)
    await session(project, "acme", "Hi again\n", ("Zero.", ""))
    # beta's usage never counts towards acme.
    other = ScriptedChatModel(script=[ScriptedTurn("Elsewhere.", input_tokens=9999)])
    models(monkeypatch, other, other)
    await session(project, "beta", "Hi\n", ("Elsewhere.", ""))

    # Review usage and claims with no LLM configured at all.
    monkeypatch.delenv("VANTE_MODELS__LEAD")
    offline = await session(
        project, "acme", "/usage\n/usage models\n/usage l1\n/status\n/claims\n/claims c1\n"
    )
    by_role, by_model, for_l1, rest = sections(
        offline.out, "› /usage\n", "› /usage models", "› /usage l1", "› /status"
    )[1:]

    assert "no lead model" in offline.out
    # Four lead calls in the first session plus one unreported and one zero-token call.
    assert row(by_role, "lead")[1:] == ["6", "310 (partial)", "39 (partial)", "349 (partial)"]
    assert row(by_role, "specialist")[1:] == ["1", "unknown", "unknown", "unknown"]
    assert row(by_role, "Total")[1:] == ["7", "310 (partial)", "39 (partial)", "349 (partial)"]
    assert "unknown: no call reported it (not zero)" in by_role
    assert "9,999" not in offline.out
    models_table = table_rows(by_model)
    assert models_table[0] == [
        "Endpoint",
        "Model",
        "Reported model",
        "Calls",
        "Input",
        "Output",
        "Total",
    ]
    # The fake provider names no endpoint, so its calls group under "unknown endpoint".
    assert [
        "unknown endpoint",
        FAKE_LEAD,
        "fake-chat-model",
        "5",
        "310 (partial)",
        "39 (partial)",
        "349 (partial)",
    ] in models_table
    assert [
        "unknown endpoint",
        FAKE_LEAD,
        "not reported",
        "1",
        "unknown",
        "unknown",
        "unknown",
    ] in models_table
    assert ["unknown endpoint", FAKE_LEAD, "zero-model", "1", "0", "0", "0"] in models_table
    assert "Usage for l1 · infra-mapper" in for_l1
    assert row(for_l1, "specialist")[1:] == ["1", "unknown", "unknown", "unknown"]
    assert "lead" not in [cells[0] for cells in table_rows(for_l1)]
    assert (
        "LLM usage: 7 calls · input 310 (partial) · output 39 (partial) · "
        "total 349 (partial) tokens · /usage for details"
    ) in rest
    assert "Claims: 1 proposed in this project · /claims to review" in rest
    assert row(rest, "c1")[1:5] == ["proposed", "acme", "0.80", "person: Jane Doe"]
    assert "c1 (entity, proposed): person: Jane Doe" in rest
    assert "analyst_input" in rest
    async with await Store.open(project) as store:
        usage = await store.list_usage("acme")
    assert sorted({row.role for row in usage}) == ["lead", "specialist"]
