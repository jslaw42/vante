"""The hidden `vante dev lead <l-id>` CLI command: running one approved lead end to end."""

import asyncio
import os
from pathlib import Path

import httpx
import pytest
from fake_containers import FakeContainerCli
from fake_llm import FAKE_LEAD, ScriptedCall, ScriptedChatModel, ScriptedTurn
from langchain_core.messages import ToolMessage
from test_adapters_dns import RESOLVER, replay_fixtures
from test_container_runner import DIGEST, FOUND_WWW, REGISTRY_FIXTURES
from typer.testing import CliRunner

from vante import cli, llm
from vante.adapters.registry import load_registry
from vante.cli import app
from vante.schema import VanteId
from vante.store import Actor, AdapterRun, LeadState, Store

runner = CliRunner()
SUBFINDER_IMAGE = f"ghcr.io/jslaw42/vante-adapter-subfinder@{DIGEST}"


@pytest.fixture(autouse=True)
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_specialists: None
) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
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


def new_investigation(name: str, *seeds: str) -> None:
    args = ["inv", "new", name]
    for seed in seeds:
        args += ["--seed", seed]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output


def approve_lead(project: Path, lead_id: str) -> None:
    async def _approve() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            await tx.transition_lead(
                VanteId.parse(lead_id), LeadState.APPROVED, actor=Actor.ANALYST
            )

    asyncio.run(_approve())


def test_dev_lead_runs_dns_and_subfinder_prints_report_links_evidence_and_proposes_followup(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW)
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),),
                input_tokens=110,
                output_tokens=20,
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                ),
                input_tokens=140,
                output_tokens=25,
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "finish",
                        {"report": "Found mail, ns1, ns2 and www under example.com."},
                    ),
                ),
                input_tokens=190,
                output_tokens=30,
            ),
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    new_investigation("acme", "domain:example.com")
    approve_lead(project, "l1")

    result = runner.invoke(app, ["dev", "lead", "l1"])

    assert result.exit_code == 0, result.output
    assert "Found mail, ns1, ns2 and www under example.com." in result.output
    assert "Proposed leads:" in result.output
    assert "l2" in result.output

    async def inspect() -> None:
        async with await Store.open(project) as store:
            l1 = await store.get_lead(VanteId.parse("l1"))
            assert l1.state is LeadState.DONE
            assert l1.result_summary == "Found mail, ns1, ns2 and www under example.com."
            assert len(l1.runs) == 2
            adapters = []
            for ev_id in l1.runs:
                ev = await store.get_evidence(ev_id)
                assert isinstance(ev.record, AdapterRun)
                adapters.append(ev.record.adapter)
            assert adapters == ["dns", "subfinder"]

            all_leads = await store.list_leads("acme")
            assert len(all_leads) == 2
            l2 = all_leads[1]
            assert l2.specialist == "infra-mapper"
            assert l2.depth == 1
            assert l2.proposed_by is Actor.BLACKBOARD
            subjects = sorted([(await store.get_entity(e)).value for e in l2.subjects])
            assert subjects == [
                "192.0.2.1",
                "2001:db8::1",
                "mail.example.com",
                "ns1.example.com",
                "ns2.example.com",
                "www.example.com",
            ]

            usage = await store.list_usage("acme")
            assert len(usage) == 3
            assert all(u.lead == l1.id for u in usage)

    asyncio.run(inspect())
    assert (project / "checkpoints.db").is_file()


def test_dev_lead_treats_pullable_adapters_as_unavailable_with_pull_hint(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    containers = FakeContainerCli(stdout=FOUND_WWW, missing_images={SUBFINDER_IMAGE})
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": "dns", "entity_ids": ["e1"]}),)
            ),
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall(
                        "finish", {"report": "Ran dns only; pull subfinder for subdomains."}
                    ),
                )
            ),
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    new_investigation("acme", "domain:example.com")
    approve_lead(project, "l1")

    result = runner.invoke(app, ["dev", "lead", "l1"])

    assert result.exit_code == 0, result.output
    assert "Ran dns only; pull subfinder for subdomains." in result.output
    assert containers.runs == []
    tool_msgs = [m for m in fake.calls[1].messages if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert "vante tools pull subfinder" in str(tool_msgs[0].content)


def test_dev_lead_exits_nonzero_when_lead_fails(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    containers = FakeContainerCli(stderr=b"crash\n", exit_status=2)
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    fake = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(
                    ScriptedCall("run_adapter", {"name": "subfinder", "entity_ids": ["e1"]}),
                )
            ),
            ScriptedTurn(content="subfinder failed; giving up"),
        ]
    )
    monkeypatch.setattr(llm, "test_chat_model", lambda *_: fake)
    monkeypatch.setenv("VANTE_MODELS__LEAD", FAKE_LEAD)

    new_investigation("acme", "domain:example.com")
    approve_lead(project, "l1")

    result = runner.invoke(app, ["dev", "lead", "l1"])

    assert result.exit_code == 1
    assert "subfinder failed; giving up" in result.output


def test_dev_lead_refuses_invalid_unknown_or_unapproved_lead(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "container_cli", FakeContainerCli)
    new_investigation("acme", "domain:example.com")

    bad_id = runner.invoke(app, ["dev", "lead", "e1"])
    assert bad_id.exit_code == 1
    assert "not a lead ID" in bad_id.output

    missing = runner.invoke(app, ["dev", "lead", "l99"])
    assert missing.exit_code == 1
    assert "l99" in missing.output

    proposed = runner.invoke(app, ["dev", "lead", "l1"])
    assert proposed.exit_code == 1
    assert "proposed" in proposed.output


def test_dev_lead_is_hidden_from_top_level_help() -> None:
    top = runner.invoke(app, ["--help"])
    assert top.exit_code == 0
    assert "dev" not in top.output

    dev_help = runner.invoke(app, ["dev", "--help"])
    assert dev_help.exit_code == 0
    assert "lead" in dev_help.output
