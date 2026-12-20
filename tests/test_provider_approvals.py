"""Provider approvals (ADR-0028): vante sends nothing to a provider the analyst's global role
defaults don't select until they approve it for the project.

Every test runs against in-memory OpenAI-compatible endpoints on loopback and asserts which
endpoint the requests reached.
"""

import asyncio
import io
import os
from collections.abc import Callable
from pathlib import Path
from typing import override

import pytest
from fake_containers import FakeContainerCli
from fake_provider import FakeEndpoint, Reply
from fake_terminal import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from test_container_runner import REGISTRY_FIXTURES
from typer.testing import CliRunner

from vante import cli
from vante.adapters.registry import load_registry
from vante.cli import app
from vante.schema import VanteId
from vante.session import run_session
from vante.store import Actor, LeadState, Store

runner = CliRunner()

HOME = "http://localhost:8001/v1"
OTHER = "http://localhost:8002/v1"
GLOBAL_CONFIG = f"""\
[providers.home]
base_url = "{HOME}"
auth = false

[providers.other]
base_url = "{OTHER}"
auth = false

[models]
lead = "home:small"
"""


@pytest.fixture(autouse=True)
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("VANTE_"):
            monkeypatch.delenv(name)
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    (xdg / "vante").mkdir(parents=True)
    (xdg / "vante" / "config.toml").write_text(GLOBAL_CONFIG)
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
def endpoint(monkeypatch: pytest.MonkeyPatch) -> FakeEndpoint:
    fake = FakeEndpoint(replies=[Reply(text="Nothing new yet.")])
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    result = runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"])
    assert result.exit_code == 0, result.output
    return directory


def override_lead(directory: Path, model: str) -> None:
    override_models(directory, lead=model)


def override_models(directory: Path, **models: str) -> None:
    config = directory / "vante.toml"
    lines = "".join(f'{role} = "{model}"\n' for role, model in models.items())
    config.write_text(config.read_text() + f"\n[models]\n{lines}")


def lead(project: Path, lead_id: str) -> tuple[LeadState, Actor | None, str | None]:
    """A lead's state, who approved it and its error."""

    async def read() -> tuple[LeadState, Actor | None, str | None]:
        async with await Store.open(project) as store:
            found = await store.get_lead(VanteId.parse(lead_id))
            audit = await store.audit_log(found.investigation)
            approvers = [
                entry.actor
                for entry in audit
                if entry.subject == found.id and entry.action == "lead_approved"
            ]
            return found.state, (approvers[0] if approvers else None), found.error

    return asyncio.run(read())


def reached(endpoint: FakeEndpoint) -> set[str]:
    """The base URLs that received a chat completion."""
    return {f"{r.url.scheme}://{r.url.host}:{r.url.port}/v1" for r in endpoint.chat_requests()}


def test_unattended_chat_refuses_an_unapproved_override_and_sends_nothing(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert result.exit_code == 1
    assert endpoint.requests == []
    assert "other" in result.output
    assert OTHER in result.output
    assert "vante providers approve other" in result.output


def test_preapproving_a_provider_lets_unattended_chat_use_it(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    approved = runner.invoke(app, ["providers", "approve", "other"])
    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert approved.exit_code == 0, approved.output
    assert OTHER in approved.output
    assert result.exit_code == 0, result.output
    assert reached(endpoint) == {OTHER}
    assert [body["model"] for body in endpoint.bodies()] == ["big"]


def test_approvals_lists_an_approval_until_it_is_revoked(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")
    assert runner.invoke(app, ["providers", "approve", "other"]).exit_code == 0

    listed = runner.invoke(app, ["providers", "approvals"])
    revoked = runner.invoke(app, ["providers", "revoke", "other"])
    after = runner.invoke(app, ["providers", "approvals"])
    again = runner.invoke(app, ["providers", "revoke", "other"])
    chat = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert listed.exit_code == 0, listed.output
    assert "other" in listed.output
    assert OTHER in listed.output
    assert revoked.exit_code == 0, revoked.output
    assert "Revoked" in revoked.output
    assert "No provider approvals" in after.output
    assert "nothing to revoke" in again.output
    assert chat.exit_code == 1
    assert endpoint.requests == []


def test_a_moved_project_needs_a_fresh_approval(
    project: Path, endpoint: FakeEndpoint, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_lead(project, "other:big")
    assert runner.invoke(app, ["providers", "approve", "other"]).exit_code == 0
    moved = project.rename(tmp_path / "moved")
    monkeypatch.chdir(moved)

    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert result.exit_code == 1
    assert endpoint.requests == []
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output


def test_a_changed_endpoint_needs_a_fresh_approval(
    project: Path, endpoint: FakeEndpoint, tmp_path: Path
) -> None:
    override_lead(project, "other:big")
    assert runner.invoke(app, ["providers", "approve", "other"]).exit_code == 0
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.write_text(config.read_text().replace(OTHER, "http://localhost:8003/v1"))

    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])
    listed = runner.invoke(app, ["providers", "approvals"])

    assert result.exit_code == 1
    assert endpoint.requests == []
    assert "http://localhost:8003/v1" in result.output
    assert "now points to http://localhost:8003/v1" in listed.output


def test_a_model_change_on_an_approved_endpoint_needs_no_new_approval(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")
    assert runner.invoke(app, ["providers", "approve", "other"]).exit_code == 0
    config = project / "vante.toml"
    config.write_text(config.read_text().replace("other:big", "other:huge"))

    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert result.exit_code == 0, result.output
    assert [body["model"] for body in endpoint.bodies()] == ["huge"]


def test_trusted_providers_need_no_approval(project: Path, endpoint: FakeEndpoint) -> None:
    override_lead(project, "home:other-model")

    approve = runner.invoke(app, ["providers", "approve", "home"])
    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert "trusted provider" in approve.output
    assert result.exit_code == 0, result.output
    assert reached(endpoint) == {HOME}
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output


def test_setup_yes_approves_no_provider(project: Path, endpoint: FakeEndpoint) -> None:
    override_lead(project, "other:big")

    setup = runner.invoke(app, ["setup", "--yes", "--minimal", "--test-llm"])
    result = runner.invoke(app, ["dev", "chat", "acme", "What do we have?"])

    assert setup.exit_code == 0, setup.output
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output
    assert result.exit_code == 1
    assert "vante providers approve other" in result.output
    assert reached(endpoint) == set()


def test_approving_an_undefined_provider_fails(project: Path) -> None:
    result = runner.invoke(app, ["providers", "approve", "nowhere"])

    assert result.exit_code == 1
    assert "no provider named 'nowhere'" in result.output


@pytest.fixture
def auto_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project that auto-approves passive leads, with its specialists on the provider 'other'."""
    directory = tmp_path / "case"
    directory.mkdir()
    monkeypatch.chdir(directory)
    assert runner.invoke(app, ["init"]).exit_code == 0
    config = directory / "vante.toml"
    config.write_text('auto_approve = "passive"\n' + config.read_text())
    override_models(directory, specialist="other:big")
    assert runner.invoke(app, ["inv", "new", "acme", "--seed", "domain:example.com"]).exit_code == 0
    return directory


def test_an_auto_approved_lead_still_needs_the_provider_approved(
    auto_project: Path, endpoint: FakeEndpoint
) -> None:
    directory = auto_project
    assert lead(directory, "l1")[:2] == (LeadState.APPROVED, Actor.AUTO_APPROVE)

    result = runner.invoke(app, ["dev", "lead", "l1"])

    assert result.exit_code == 1
    assert endpoint.requests == []
    assert "vante providers approve other" in result.output
    state, _, error = lead(directory, "l1")
    assert state is LeadState.FAILED
    assert error is not None
    assert "vante providers approve other" in error


class Answer(DummyOutput):
    """Answers the first provider question once it has been drawn, as the analyst would, then
    types `after`. `typeahead` arrives while the question is still being drawn."""

    def __init__(
        self, send: Callable[[str], None], answer: str, after: str, typeahead: str = ""
    ) -> None:
        self.send = send
        self.answer = answer
        self.after = after
        self.typeahead = typeahead
        self.text = ""
        self.answered = False

    @override
    def write(self, data: str) -> None:
        self.text += data
        if not self.answered and "[y/N]" in self.text:
            self.answered = True
            if self.typeahead:
                self.send(self.typeahead)
            asyncio.get_running_loop().call_soon(self.send, f"{self.answer}\n{self.after}")


def questions(out: str) -> int:
    """How many provider questions a session asked."""
    return out.count("would use a provider this project hasn't approved")


async def session(
    project: Path,
    lines: str,
    answer: str = "n",
    after: str = "/quit\n",
    *,
    quit_after_lead: bool = False,
    after_reply: str | None = None,
    typeahead: str = "",
) -> str:
    """Run a session that types `lines`, answers the first provider question with `answer` and
    then types `after` (or quits once a lead finishes, or once `after_reply` is shown); returns
    the console output."""
    buf = io.StringIO()
    console = Console(file=buf, width=200, no_color=True)
    with create_pipe_input() as pipe:
        output = Answer(pipe.send_text, answer, after if after_reply is None else "", typeahead)
        pipe.send_text(lines)

        async def quit_after_reply(reply: str) -> None:
            while reply not in buf.getvalue():
                await asyncio.sleep(0.01)
            pipe.send_text(after)

        waiting = (
            None if after_reply is None else asyncio.create_task(quit_after_reply(after_reply))
        )

        async def quit_on_finish(*_: object) -> None:
            pipe.send_text("/quit\n")

        await asyncio.wait_for(
            run_session(
                project,
                "acme",
                registry=load_registry(
                    adapters_dir=REGISTRY_FIXTURES / "adapters",
                    lock=REGISTRY_FIXTURES / "images.lock",
                ),
                containers=FakeContainerCli(),
                prompt_input=pipe,
                prompt_output=output,
                console=console,
                on_lead_finished=quit_on_finish if quit_after_lead else None,
            ),
            timeout=10,
        )
        if waiting is not None:
            waiting.cancel()
    return buf.getvalue()


async def test_denying_a_provider_in_a_session_sends_nothing_and_the_session_goes_on(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    out = await session(project, "What do we have?\n", "n", after="/leads\n/quit\n")

    assert questions(out) == 1
    assert f"project config {project / 'vante.toml'} (models.lead)" in out
    assert "Provider: other" in out
    assert f"Endpoint: {OTHER}" in out
    assert "Model:    big" in out
    assert "conversation history" in out
    assert endpoint.requests == []
    assert "nothing was sent to the provider 'other'" in out
    assert "vante setup" not in out
    assert "l1" in out  # /leads still ran after the denial
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output


async def test_approving_a_provider_in_a_session_is_remembered_for_the_project(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")
    endpoint.replies = [Reply(text="Nothing new yet."), Reply(text="Still nothing.")]

    out = await session(project, "What do we have?\n", "y", after_reply="Nothing new yet.")
    again = await session(project, "Anything else?\n", "n", after_reply="Still nothing.")

    assert questions(out) == 1
    assert "Nothing new yet." in out
    assert questions(again) == 0
    assert reached(endpoint) == {OTHER}
    assert len(endpoint.chat_requests()) == 2
    assert "other" in runner.invoke(app, ["providers", "approvals"]).output


async def test_keys_typed_before_the_provider_question_shows_cannot_approve_it(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    out = await session(project, "What do we have?\n", "n", typeahead="y\n")

    assert questions(out) == 1
    assert endpoint.requests == []
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output


def fail_lead(project: Path, lead_id: str) -> None:
    """Leave `lead_id` failed with a report the lead agent hasn't taken yet."""

    async def write() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            lid = VanteId.parse(lead_id)
            await tx.transition_lead(lid, LeadState.APPROVED, actor=Actor.ANALYST)
            await tx.transition_lead(lid, LeadState.RUNNING, actor=Actor.SYSTEM)
            await tx.transition_lead(lid, LeadState.FAILED, actor=Actor.SYSTEM, error="timeout")

    asyncio.run(write())


def reported(project: Path, lead_id: str) -> bool:
    async def read() -> bool:
        async with await Store.open(project) as store:
            return (await store.get_lead(VanteId.parse(lead_id))).reported_at is not None

    return asyncio.run(read())


async def test_denying_at_startup_leaves_reports_for_later_and_sends_nothing(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")
    await asyncio.to_thread(fail_lead, project, "l1")

    out = await session(project, "", "n", after="/quit\n")

    assert questions(out) == 1
    assert endpoint.requests == []
    assert not await asyncio.to_thread(reported, project, "l1")


async def test_a_session_without_pending_reports_asks_nothing_until_chat(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    out = await session(project, "/leads\n/quit\n")

    assert questions(out) == 0
    assert endpoint.requests == []


async def test_a_specialist_lead_in_a_session_asks_and_fails_when_denied(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_models(project, specialist="other:big")
    out = await session(project, "/approve l1\n", "n", after="", quit_after_lead=True)

    assert questions(out) == 1
    assert "the infra-mapper specialist would use" in out.lower()
    assert "the infra-mapper specialist definition" not in out  # the project config selects it
    assert f"project config {project / 'vante.toml'} (models.specialist)" in out
    assert OTHER not in reached(endpoint)
    state, _, error = await asyncio.to_thread(lead, project, "l1")
    assert state is LeadState.FAILED
    assert error is not None
    assert "vante providers approve other" in error


async def test_an_auto_approved_lead_in_a_session_still_asks_before_using_a_provider(
    auto_project: Path, endpoint: FakeEndpoint
) -> None:
    directory = auto_project

    out = await session(directory, "", "n", after="", quit_after_lead=True)

    assert questions(out) == 1
    assert OTHER not in reached(endpoint)
    state, approver, error = await asyncio.to_thread(lead, directory, "l1")
    assert (state, approver) == (LeadState.FAILED, Actor.AUTO_APPROVE)
    assert error is not None
    assert "vante providers approve other" in error
