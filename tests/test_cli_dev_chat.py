"""The hidden `vante dev chat <investigation> "<text>"` CLI command: one lead-agent chat turn."""

import asyncio
import os
from pathlib import Path

import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn, graph_result
from langchain_core.messages import ToolMessage
from test_container_runner import REGISTRY_FIXTURES
from typer.testing import CliRunner

from vante import cli, llm
from vante.adapters.registry import load_registry
from vante.agents import lead as lead_module
from vante.cli import app
from vante.schema import VanteId
from vante.store import Actor, LeadState, Store

runner = CliRunner()


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)
    monkeypatch.setattr(
        cli,
        "adapter_registry",
        lambda: load_registry(
            adapters_dir=REGISTRY_FIXTURES / "adapters",
            lock=REGISTRY_FIXTURES / "images.lock",
        ),
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    return directory


def new_investigation(name: str, *seeds: str, purpose: str = "") -> None:
    args = ["inv", "new", name]
    for seed in seeds:
        args += ["--seed", seed]
    if purpose:
        args += ["--purpose", purpose]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def test_dev_chat_runs_one_turn_with_tools_proposes_lead_and_records_usage(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("find_entities", {"text": "example.com"}),),
                input_tokens=100,
                output_tokens=15,
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "propose_lead",
                        {
                            "specialist": "infra-mapper",
                            "subjects": ["e1"],
                            "rationale": "Check DNS and subdomains for e1.",
                        },
                    ),
                ),
                input_tokens=120,
                output_tokens=20,
            ),
            ScriptedTurn(
                content="We have e1 (example.com) and I proposed an infra-mapper lead.",
                input_tokens=140,
                output_tokens=25,
            ),
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    new_investigation("acme", "domain:example.com", purpose="Map external footprint")

    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert result.exit_code == 0, result.output
    assert "We have e1 (example.com) and I proposed an infra-mapper lead." in result.output
    assert "Proposed leads:" in result.output
    assert "l2" in result.output

    # Verify find_entities actually succeeded and returned e1 in the ToolMessage.
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    payload = graph_result(tool_msgs[0])
    assert payload["entities"][0]["id"] == "e1"
    assert payload["entities"][0]["value"] == "example.com"

    async def inspect() -> None:
        async with await Store.open(project) as store:
            leads = await store.list_leads("acme")
            assert len(leads) == 2
            assert leads[1].proposed_by is Actor.LEAD_AGENT
            usage = await store.list_usage("acme")
            assert len(usage) == 3
            assert all(u.role == "lead" and u.lead is None for u in usage)

    asyncio.run(inspect())
    assert (project / "checkpoints.db").is_file()


def test_dev_chat_delivers_pending_report_before_answering(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_investigation("acme", "domain:example.com")

    async def finish_l1() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            l1 = VanteId.parse("l1")
            await tx.transition_lead(l1, LeadState.APPROVED, actor=Actor.ANALYST)
            await tx.transition_lead(l1, LeadState.RUNNING, actor=Actor.SYSTEM)
            await tx.transition_lead(
                l1,
                LeadState.DONE,
                actor=Actor.SYSTEM,
                result_summary="DNS found mail.example.com.",
            )

    asyncio.run(finish_l1())

    fake = ScriptedChatModel(
        script=[
            "Lead l1 finished with mail.example.com.",
            "Rolling brief: example.com has mail.example.com.",
            "Yes, l1 just reported mail.example.com.",
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    result = runner.invoke(app, ["dev", "chat", "acme", "Any updates?"])

    assert result.exit_code == 0, result.output
    assert "Lead l1 finished with mail.example.com." in result.output
    assert "Yes, l1 just reported mail.example.com." in result.output

    async def inspect() -> None:
        async with await Store.open(project) as store:
            inv = await store.get_investigation("acme")
            assert inv.brief == "Rolling brief: example.com has mail.example.com."
            l1 = await store.get_lead(VanteId.parse("l1"))
            assert l1.reported_at is not None

    asyncio.run(inspect())


def test_dev_chat_refuses_unknown_investigation_and_blank_text(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_investigation("acme", "domain:example.com")

    missing = runner.invoke(app, ["dev", "chat", "nonexistent", "Hello?"])
    assert missing.exit_code == 1
    assert "nonexistent" in missing.output

    blank = runner.invoke(app, ["dev", "chat", "acme", "   "])
    assert blank.exit_code == 1
    assert "blank" in blank.output.lower()


def test_dev_chat_exits_cleanly_on_recursion_limit_after_streamed_text(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lead_module, "_DEFAULT_RECURSION_LIMIT", 4)
    new_investigation("acme", "domain:example.com")

    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                content="Working on it...",
                tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),),
            ),
            *[
                ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "domain"}),))
                for _ in range(5)
            ],
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    result = runner.invoke(app, ["dev", "chat", "acme", "Loop"])

    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Working on it...\nerror:" in result.output
    assert "recursion limit" in result.output


def test_dev_chat_reports_a_providers_error_reply_without_a_traceback(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_investigation("acme", "domain:example.com")
    # The LLM client raises a ValueError when a provider answers with an error body.
    fake = ScriptedChatModel(script=[ValueError("the model is overloaded")])
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    result = runner.invoke(app, ["dev", "chat", "acme", "Hello"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "error: the model is overloaded" in result.stderr


def test_dev_chat_is_hidden_from_top_level_help() -> None:
    top = runner.invoke(app, ["--help"])
    assert top.exit_code == 0
    assert "dev" not in top.output

    dev_help = runner.invoke(app, ["dev", "--help"])
    assert dev_help.exit_code == 0
    assert "chat" in dev_help.output
