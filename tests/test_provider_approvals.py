"""Provider approvals (ADR-0028): vante sends nothing to a provider the analyst's global role
defaults don't select until they approve it for the project.

Every test runs against in-memory OpenAI-compatible endpoints on loopback and asserts which
endpoint the requests reached.
"""

import asyncio
from pathlib import Path

import pytest
from cli_support import runner
from fake_provider import FakeEndpoint, Reply
from fake_terminal import Script, type_while_drawing
from provider_support import HOME, OTHER, Then, override_models, questions, reached, session

from vante.cli import app
from vante.schema import VanteId
from vante.store import Actor, LeadState, LeadTransition, Store


@pytest.fixture(autouse=True)
def environment(provider_environment: None) -> None:
    """Run every test here against the two loopback providers."""


@pytest.fixture
def project(project: Path, acme: None) -> Path:
    """The shared project, with the investigation `acme` in it."""
    return project


def override_lead(directory: Path, model: str) -> None:
    override_models(directory, lead=model)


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


async def test_denying_a_provider_in_a_session_sends_nothing_and_the_session_goes_on(
    project: Path, endpoint: FakeEndpoint
) -> None:
    override_lead(project, "other:big")

    out = await session(project, "What do we have?\n", "n", then=Then("/leads\n/quit\n"))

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

    out = await session(
        project, "What do we have?\n", "y", then=Then(after_reply="Nothing new yet.")
    )
    again = await session(project, "Anything else?\n", "n", then=Then(after_reply="Still nothing."))

    assert questions(out) == 1
    assert "Nothing new yet." in out
    assert questions(again) == 0
    assert reached(endpoint) == {OTHER}
    assert len(endpoint.chat_requests()) == 2
    assert "other" in runner.invoke(app, ["providers", "approvals"]).output


async def test_keys_typed_before_the_provider_question_shows_cannot_approve_it(
    project: Path, endpoint: FakeEndpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    override_lead(project, "other:big")
    pipe = Script()
    type_while_drawing(monkeypatch, pipe, "Approve other for this project?", "y\n")

    out = await session(project, "What do we have?\n", "n", pipe=pipe)

    assert questions(out) == 1
    assert endpoint.requests == []
    assert "No provider approvals" in runner.invoke(app, ["providers", "approvals"]).output


def fail_lead(project: Path, lead_id: str) -> None:
    """Leave `lead_id` failed with a report the lead agent hasn't taken yet."""

    async def write() -> None:
        async with await Store.open(project) as store, store.write() as tx:
            lid = VanteId.parse(lead_id)
            await tx.transition_lead(lid, LeadTransition(LeadState.APPROVED, Actor.ANALYST))
            await tx.transition_lead(lid, LeadTransition(LeadState.RUNNING, Actor.SYSTEM))
            await tx.transition_lead(
                lid, LeadTransition(LeadState.FAILED, Actor.SYSTEM, error="timeout")
            )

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

    out = await session(project, "", "n", then=Then("/quit\n"))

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
    out = await session(project, "/approve l1\n", "n", then=Then("", quit_after_lead=True))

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

    out = await session(directory, "", "n", then=Then("", quit_after_lead=True))

    assert questions(out) == 1
    assert OTHER not in reached(endpoint)
    state, approver, error = await asyncio.to_thread(lead, directory, "l1")
    assert (state, approver) == (LeadState.FAILED, Actor.AUTO_APPROVE)
    assert error is not None
    assert "vante providers approve other" in error
