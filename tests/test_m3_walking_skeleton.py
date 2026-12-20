"""The M3 walking skeleton (#56): supervise the first lead, resume, then lose checkpoints."""

import asyncio
import io
import json
import os
from pathlib import Path
from threading import Timer
from typing import Any, override

import httpx
import keyring
import pytest
from fake_containers import FakeContainerCli
from fake_llm import ScriptedCall, ScriptedChatModel, ScriptedTurn
from fake_provider import FakeEndpoint
from fake_terminal import create_pipe_input
from rich.console import Console
from test_adapters_dns import RESOLVER, replay_fixtures
from test_cli_setup import ACCOUNT, GLOBAL, KEY
from test_m2_walking_skeleton import FOUND_UNDER_EXAMPLE_COM, SUBFINDER, registry, subfinder_image
from test_session import PullAnswer
from typer.testing import CliRunner

from vante import cli, llm
from vante.config import ModelRole
from vante.store import Lead, Store

SUMMARY = "Mapping complete. Review l2."
BRIEF = "l1 found two IPs and eleven hosts. l2 awaits approval."
QUESTION = "what did you find?"
ANSWER = "e1 resolves to 192.0.2.1 (e2, v2)."


def invoke(*args: str, stdin: str | None = None) -> str:
    result = CliRunner().invoke(cli.app, list(args), input=stdin)
    assert result.exit_code == 0, result.output
    return result.stdout


def session(monkeypatch: pytest.MonkeyPatch, commands: str) -> str:
    with create_pipe_input() as pipe:
        # The dispatcher runs in the background. Wait for the report before asking about it.
        class Transcript(io.StringIO):
            @override
            def write(self, text: str, /) -> int:
                written = super().write(text)
                if text.strip() == f"● {SUMMARY}":
                    pipe.send_text(f"{QUESTION}\n")
                if text.startswith("Worked for") and any(
                    reply in self.getvalue()
                    for reply in (ANSWER, "We left l2 proposed.", "Starting from the brief.")
                ):
                    pipe.send_text("/quit\n")
                return written

        transcript = Transcript()
        console = Console(file=transcript, width=140, no_color=True, highlight=False)
        output = PullAnswer(pipe.send_text, "yes")
        monkeypatch.setattr(cli, "session_io", lambda: (pipe, output, console))
        pipe.send_text(commands)
        # A missing prompt or report must fail the test instead of hanging CI.
        timeout = Timer(20, pipe.send_text, args=("\x04\x04",))
        timeout.start()
        try:
            invoke("open", "acme")
        finally:
            timeout.cancel()
            timeout.join()
        if "/approve" in commands:
            assert "subfinder's image isn't pulled" in output.text
            assert "Pull it now? [Y/n]" in output.text
        return transcript.getvalue()


async def backlog() -> list[Lead]:
    async with await Store.open(Path.cwd()) as store:
        return await store.list_leads("acme")


async def check_records() -> None:
    async with await Store.open(Path.cwd()) as store:
        assert (await store.get_investigation("acme")).brief == BRIEF
        assert {row.role for row in await store.list_usage("acme")} == {"lead", "specialist"}
        assert [(row.actor, row.action) for row in await store.audit_log()] == [
            ("analyst", "investigation_created"),
            ("analyst", "seed_added"),
            ("blackboard", "lead_proposed"),
            ("analyst", "lead_approved"),
            ("system", "lead_running"),
            ("system", "lead_done"),
            ("blackboard", "lead_proposed"),
            ("lead_agent", "brief_updated"),
        ]


@pytest.fixture
def agent() -> ScriptedChatModel:
    return ScriptedChatModel(
        script=[
            SUMMARY,
            BRIEF,
            ScriptedTurn(tool_calls=(ScriptedCall("find_entities", {"type": "ip"}),)),
            ANSWER,
            "We left l2 proposed.",
            "Starting from the brief.",
        ]
    )


@pytest.fixture
def supervised_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: ScriptedChatModel
) -> dict[str, Any]:
    for name in list(os.environ):
        if name.startswith(("VANTE_", "OPENAI_", "AZURE_OPENAI_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    global_config = tmp_path / "xdg" / "vante" / "config.toml"
    global_config.parent.mkdir(parents=True)
    global_config.write_text(GLOBAL)
    monkeypatch.setenv("VANTE_DNS__RESOLVER", RESOLVER)
    monkeypatch.setattr(cli, "dev_run_transport", lambda: httpx.MockTransport(replay_fixtures))
    containers = FakeContainerCli(stdout=subfinder_image(tmp_path), missing_images={SUBFINDER})
    monkeypatch.setattr(cli, "adapter_registry", registry)
    monkeypatch.setattr(cli, "container_cli", lambda: containers)
    project = tmp_path / "case"
    project.mkdir()
    monkeypatch.chdir(project)

    with monkeypatch.context() as setup:
        FakeEndpoint().install(setup)
        invoke("setup", "--minimal", "--test-llm", stdin=f"{KEY}\n")
    assert keyring.get_password("vante", ACCOUNT) == KEY
    invoke("init")
    invoke(
        "inv", "new", "acme", "--purpose", "Map our infrastructure", "--seed", "domain:example.com"
    )
    [seed] = asyncio.run(backlog())
    assert (str(seed.id), seed.specialist, seed.proposed_by, seed.state) == (
        "l1",
        "infra-mapper",
        "blackboard",
        "proposed",
    )
    assert not containers.pulls

    specialist = ScriptedChatModel(
        script=[
            ScriptedTurn(
                tool_calls=(ScriptedCall("run_adapter", {"name": name, "entity_ids": ["e1"]}),)
            )
            for name in ("dns", "subfinder")
        ]
        + [
            ScriptedTurn(
                tool_calls=(ScriptedCall("finish", {"report": "Two IPs and eleven hosts."}),)
            )
        ]
    )
    monkeypatch.setattr(
        llm,
        "test_chat_model",
        lambda role, *_: specialist if role == ModelRole.SPECIALIST else agent,
    )
    out = session(monkeypatch, "/leads\n/approve l1\n")
    assert containers.pulls == [SUBFINDER]
    assert f"● {ANSWER}" in out.splitlines()
    assert f"● {SUMMARY}" in out.splitlines()
    result = agent.calls[-1].messages[-1]
    assert result.type == "tool"
    assert json.loads(result.text)["entities"][0] == {
        "id": "e2",
        "type": "ip",
        "value": "192.0.2.1",
        "evidence": ["v2"],
    }
    leads = asyncio.run(backlog())
    first, follow_up = leads
    assert first.id == seed.id
    assert first.state == "done"
    assert first.reported_at is not None
    assert (str(follow_up.id), follow_up.specialist, follow_up.proposed_by, follow_up.state) == (
        "l2",
        "infra-mapper",
        "blackboard",
        "proposed",
    )
    resumed = session(monkeypatch, "/leads\nWhere did we leave off?\n")
    assert "We left l2 proposed." in resumed
    messages = [message.text for message in agent.calls[-1].messages]
    assert QUESTION in messages
    assert ANSWER in messages
    assert asyncio.run(backlog()) == leads
    asyncio.run(check_records())

    document = json.loads(invoke("export", "--format", "json"))
    values = {entity["id"]: entity["value"] for entity in document["entities"]}
    assert sorted(values[str(subject)] for subject in follow_up.subjects) == sorted(
        [*FOUND_UNDER_EXAMPLE_COM, "ns1.example.com", "ns2.example.com"]
    )
    runs = [ev for ev in document["evidence"] if ev["kind"] == "adapter_run"]
    assert [ev["adapter"] for ev in runs] == ["dns", "subfinder"]
    assert [ev["id"] for ev in runs] == list(map(str, first.runs))
    return document


def test_m3_walking_skeleton(
    supervised_loop: dict[str, Any], agent: ScriptedChatModel, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = supervised_loop
    # Include any SQLite WAL or journal left beside the databases.
    stored = sorted(Path.cwd().glob("*.db*"))
    assert {"vante.db", "checkpoints.db"} <= {path.name for path in stored}
    for path in stored:
        assert KEY.encode() not in path.read_bytes(), path.name
    Path("checkpoints.db").unlink()
    fresh = session(monkeypatch, "/status\nWhat is pending?\n")
    assert "Starting from the brief." in fresh
    assert BRIEF in fresh
    assert BRIEF in agent.calls[-1].messages[0].text
    assert QUESTION not in [message.text for message in agent.calls[-1].messages]
    assert json.loads(invoke("export", "--format", "json")) == document
    evidence = {ev["id"] for ev in document["evidence"]}
    assert document["relations"]
    for fact in [*document["entities"], *document["relations"]]:
        assert fact["evidence"]
        assert set(fact["evidence"]) <= evidence


@pytest.mark.xfail(strict=True, reason="#123: the JSON export omits each adapter run's lead")
def test_export_links_adapter_runs_to_l1(supervised_loop: dict[str, Any]) -> None:
    document = supervised_loop
    runs = [ev for ev in document["evidence"] if ev["kind"] == "adapter_run"]
    assert [ev["lead"] for ev in runs] == ["l1", "l1"]
