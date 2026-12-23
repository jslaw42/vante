"""Every session command's help, usage error, completion and dispatch agree (issue #283)."""

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_registry import (
    fixture_registry,
)
from fake_terminal import PanelOutput, Script, capture_console
from prompt_toolkit.completion import CompleteEvent, Completion
from prompt_toolkit.document import Document
from session_support import (
    review,
    setup_project,
    table_rows,
)

from vante.agents import Surroundings
from vante.completions import CommandCompletion
from vante.error_log import error_log_path, install_error_log
from vante.schema import (
    VanteId,
)
from vante.session import Session, SessionHost, _commands, run_session
from vante.session._command_definition import CompletionSnapshot, SessionCommand
from vante.session._commands import SESSION_COMMANDS, VanteCompleter
from vante.store import Store

pytestmark = pytest.mark.usefixtures("session_environment")

SNAPSHOT = CompletionSnapshot(
    entity_ids=(("e1", "domain: example.com"),),
    lead_ids=(("l1", "proposed"),),
    claim_ids=(("c1", "proposed"),),
    active_lead_ids=("l1",),
    specialists=("infra-mapper",),
)
FIRST_ARGUMENTS = {
    "/leads": ["proposed", "approved", "running", "done", "failed", "dismissed", "open", "all"],
    "/approve": ["l1"],
    "/dismiss": ["l1"],
    "/auto": ["off", "passive", "on"],
    "/run": ["infra-mapper"],
    "/jobs": ["l1"],
    "/cancel": ["l1"],
    "/entity": ["e1"],
    "/seed": ["e1"],
    "/claims": ["all", "confirmed", "rejected", "l1", "c1"],
    "/confirm": ["c1"],
    "/reject": ["c1"],
    "/usage": ["models", "adapters", "l1"],
    "/status": [],
    "/find": [],
    "/help": [],
    "/quit": [],
}
"""What completion offers after each command and a space, given `SNAPSHOT`."""
HINTS = {
    "/approve": " (e.g. /approve l1 l3-l7)",
    "/dismiss": " (e.g. /dismiss l1 l3-l7)",
    "/run": " (e.g. /run infra-mapper e1 e3-e7)",
    "/confirm": " (one claim at a time)",
}


def complete(line: str) -> list[Completion]:
    completer = VanteCompleter(SNAPSHOT)
    return list(completer.get_completions(Document(line), CompleteEvent()))


async def help_rows(project: Path) -> dict[str, tuple[str, str]]:
    """Each command `/help` lists, with its usage and description."""
    rows = [cells for cells in table_rows(await review(project, "/help\n")) if cells[0][:1] == "/"]
    return {usage.split()[0]: (usage, description) for usage, description in rows}


async def test_help_and_completion_describe_every_command_alike(tmp_path: Path) -> None:
    shown = await help_rows(await setup_project(tmp_path))
    offered = complete("/")

    assert list(shown) == [c.name for c in SESSION_COMMANDS] == [c.text for c in offered]
    for completion in offered:
        assert isinstance(completion, CommandCompletion)
        usage, description = shown[completion.text]
        assert completion.display_meta_text == description
        argument = usage.partition(" ")[2]
        expected = {"": "none", "<": "required", "[": "optional"}[argument[:1]]
        assert completion.argument == expected, usage


async def test_a_wrong_argument_count_shows_the_usage_from_help(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    # Free text and lists have no upper limit.
    unlimited = {"/approve", "/dismiss", "/run", "/seed", "/reject", "/find"}
    lines: dict[str, str] = {}
    for name, (usage, _) in (await help_rows(project)).items():
        arguments = usage.split()[1:]
        required = [a for a in arguments if a.startswith("<")]
        if required:
            lines[" ".join([name, *["x"] * (len(required) - 1)])] = usage
        if name not in unlimited:
            lines[" ".join([name, *["x"] * (len(arguments) + 1)])] = usage

    # The space closes the command's own completion, so Enter sends the line as it is.
    out = await review(project, "".join(f"{line} \n" for line in lines))

    shown = [line.strip() for line in out.splitlines() if line.strip().startswith("Usage: ")]
    assert shown == [f"Usage: {u}{HINTS.get(u.split()[0], '')}" for u in lines.values()]


@pytest.mark.parametrize("command", SESSION_COMMANDS, ids=lambda command: command.name)
def test_completion_offers_each_command_its_arguments(command: SessionCommand) -> None:
    assert [c.text for c in complete(f"{command.name} ")] == FIRST_ARGUMENTS[command.name]


@pytest.mark.parametrize("command", SESSION_COMMANDS, ids=lambda command: command.name)
def test_a_command_that_names_ids_takes_several(command: SessionCommand) -> None:
    several = 20
    assert command.accepts(several) or "<ids>" not in command.usage


async def test_a_command_needs_only_its_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def greet(current: Session, args: list[str]) -> bool:
        current.echo(f"Hello {args[0]}")
        return True

    command = SessionCommand(
        "/greet",
        "<name>",
        "Greet someone",
        greet,
        candidates=lambda _snapshot, _before: [("Jane", "a person")],
    )
    monkeypatch.setattr(_commands, "SESSION_COMMANDS", (*SESSION_COMMANDS, command))
    project = await setup_project(tmp_path)

    assert (await help_rows(project))["/greet"] == ("/greet <name>", "Greet someone")
    assert [c.text for c in complete("/gr")] == ["/greet"]
    assert [c.text for c in complete("/greet ")] == ["Jane"]
    assert complete("/greet Jane ") == []
    out = await review(project, "/greet Jane\n/greet \n/gret\n")
    assert "Hello Jane" in out
    assert "Usage: /greet <name>" in out
    assert "Did you mean '/greet'?" in out


def test_whitespace_other_than_a_space_starts_the_next_argument() -> None:
    assert "open" in [c.text for c in complete("/leads \t")]


async def test_status_help_unknown_suggestions_and_planned_commands(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path, purpose="Check status and help")
    console, buf = capture_console()

    pipe = Script()
    pipe.send_text("/status\n/help\n/aprove\n/zzz\n/budget\n/graph\n/report\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "Check status and help" in out
    assert "/leads" in out
    assert "/approve" in out
    assert "Did you mean '/approve'" in out
    assert "Unknown command '/zzz'" in out
    # Planned commands say so; implemented ones don't.
    assert "/seed <type:value|entity-id>" in out
    assert "/seed is not implemented yet" not in out
    assert "M7" in out
    for cmd, milestone in [
        ("/graph", "M7"),
        ("/report", "M7"),
    ]:
        assert any(cmd in line and milestone in line for line in out.splitlines()), (
            f"expected {cmd} to mention {milestone} in:\n{out}"
        )
    # Claim decisions are commands, not placeholders.
    assert "/confirm is not implemented yet" not in out
    assert "/reject is not implemented yet" not in out
    assert "/confirm <claim-id>" in out
    assert "/reject <ids> [reason]" in out
    # Billing belongs to gateways and providers, so /budget is gone, not postponed (ADR-0030).
    assert "Unknown command '/budget'" in out
    assert "/budget is not implemented yet" not in out


async def test_find_searches_the_transcript_until_esc(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    console, buf = capture_console()
    output = PanelOutput()
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                transport=dns_transport(),
            ),
            host=SessionHost(driver=pipe.drive(output, console)),
        )
    )
    try:
        async with asyncio.timeout(10):
            pipe.send_text("/help\n/find SHOW AVAILABLE\n")
            await output.showing("match 1 of 1")
            assert "find: SHOW AVAILABLE" in output.current
            # Esc returns to the input, and the next line is a command again.
            pipe.send_text("\x1b/find don't\n")
            await output.showing("no matches")
            assert "Invalid command syntax" not in buf.getvalue()
            pipe.send_text("\x1b")
            await output.showing("? for shortcuts")
    finally:
        pipe.send_text("/quit\n")
        await asyncio.wait_for(task, 10)
    out = buf.getvalue()
    assert "/find [text]" in out
    # The search leaves no entry of its own to match the next one.
    assert "/find" not in out.replace("/find [text]", "")


async def test_failing_command_prints_redacted_error_and_keeps_session_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api_key = "sk-ant-command-failure-key-55555"
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", api_key)
    install_error_log()
    project = await setup_project(tmp_path)
    console, buf = capture_console()

    async def broken_get_entity(self: Store, entity_id: VanteId) -> Any:
        raise RuntimeError(f"store exploded with {api_key}")

    monkeypatch.setattr(Store, "get_entity", broken_get_entity)

    pipe = Script()
    pipe.send_text("/entity e1\n/status\n/quit\n")
    await run_session(
        project,
        "acme",
        surroundings=Surroundings(
            registry=fixture_registry(), containers=FakeContainerCli(), transport=dns_transport()
        ),
        host=SessionHost(driver=pipe.drive(PanelOutput(), console)),
    )

    out = buf.getvalue()
    assert "error: store exploded with [REDACTED:" in out
    assert api_key not in out
    assert "Traceback" not in out
    log = error_log_path().read_text()
    assert "in broken_get_entity" in log
    assert "RuntimeError: store exploded with [REDACTED:" in log
    assert api_key not in log
    assert "Active jobs: none" in out
