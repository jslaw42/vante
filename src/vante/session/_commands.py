"""The slash commands: their list, which help, completion and dispatch share, and the dispatch."""

import difflib
import shlex
from collections.abc import Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, override

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from rich.table import Table
from rich.text import Text

from vante.completions import CommandCompletion
from vante.schema import is_id_argument
from vante.session._claim_commands import (
    CLAIM_FILTERS,
    claims_command,
    confirm_command,
    reject_command,
)
from vante.session._command_definition import CompletionSnapshot, SessionCommand
from vante.session._entity_commands import entity_command, seed_command
from vante.session._job_commands import cancel_command, jobs_command
from vante.session._lead_commands import (
    AUTO_POLICIES,
    LEAD_FILTERS,
    approve_command,
    auto_command,
    dismiss_command,
    leads_command,
    run_command,
)
from vante.session._status_command import status_command
from vante.session._usage_command import USAGE_VIEWS, usage_command
from vante.store import ClaimStatus

if TYPE_CHECKING:
    from vante.session._session import Session

_FUTURE_MILESTONE_COMMANDS: Mapping[str, str] = {
    "/graph": "M7 (Graph view and reports)",
    "/report": "M7 (Graph view and reports)",
}


def command_named(name: str) -> SessionCommand | None:
    return next((command for command in SESSION_COMMANDS if command.name == name), None)


async def dispatch_command(session: "Session", line: str) -> bool:
    """Dispatch a slash command. Returns `False` when the session should exit."""
    try:
        # Rejection reasons and search text are free text. Preserve punctuation and
        # internal whitespace, so the audit log can redact the original reason.
        parts = line.split(maxsplit=1)
        command = command_named(parts[0].lower())
        if command is None or not command.free_text:
            parts = shlex.split(line)
    except ValueError as error:
        session.echo(f"Invalid command syntax: {error}", style="red")
        return True
    name, args = parts[0].lower(), parts[1:]
    command = command_named(name)
    if command is not None:
        if command.accepts(len(args)):
            return await command.handler(session, args)
        session.echo(command.usage_error, style="red")
        return True
    milestone = _FUTURE_MILESTONE_COMMANDS.get(name)
    if milestone is not None:
        session.echo(
            f"{name} is not implemented yet; it arrives in {milestone}.",
            style="yellow",
        )
        return True
    matches = difflib.get_close_matches(
        name, [known.name for known in SESSION_COMMANDS], n=1, cutoff=0.6
    )
    if matches:
        session.echo(
            f"Unknown command {name!r}. Did you mean {matches[0]!r}? Use /help to list commands.",
            style="red",
        )
    else:
        session.echo(f"Unknown command {name!r}. Use /help to list commands.", style="red")
    return True


async def find_command(session: "Session", args: list[str]) -> bool:
    """Search the transcript until Esc; a question from a background job ends the search."""
    await session.search(args[0] if args else "")
    return True


async def help_command(session: "Session", args: list[str]) -> bool:
    table = Table(show_edge=False)
    table.add_column("Command", no_wrap=True)
    table.add_column("Description")
    for command in SESSION_COMMANDS:
        table.add_row(Text(command.usage), Text(command.help))
    session.print(table)
    return True


async def quit_command(session: "Session", args: list[str]) -> bool:
    return not await session.confirm_quit()


class VanteCompleter(Completer):
    """Tab-completes slash commands, their arguments and vante IDs from a `CompletionSnapshot`."""

    def __init__(self, snapshot: CompletionSnapshot | None = None) -> None:
        self.snapshot = CompletionSnapshot() if snapshot is None else snapshot

    @override
    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        text = document.text_before_cursor
        stripped = text.lstrip()

        if not stripped or (stripped.startswith("/") and " " not in stripped):
            prefix = stripped.lower()
            for command in SESSION_COMMANDS:
                if command.name.startswith(prefix):
                    yield CommandCompletion(
                        command.name,
                        start_position=-len(stripped),
                        summary=command.help,
                        argument=command.argument,
                    )
            return

        if stripped.startswith("/"):
            yield from self._complete_command_args(stripped)
            return

        # Chat text: `@` completes entity IDs and `$` lead IDs. Accepting one replaces the
        # sigil too, so the lead agent sees the bare vante ID.
        word = document.get_word_before_cursor(WORD=True)
        if word.startswith("@"):
            yield from _matching(self.snapshot.entity_ids, word[1:], sigil="@")
        elif word.startswith("$"):
            yield from _matching(self.snapshot.lead_ids, word[1:], sigil="$")

    def _complete_command_args(self, stripped: str) -> Iterator[Completion]:
        name, *before = stripped.split()
        word = "" if stripped[-1].isspace() else before.pop()
        command = command_named(name.lower())
        if command is not None:
            yield from _matching(command.completions(self.snapshot, before), word)


def _matching(
    candidates: Iterable[tuple[str, str]], word: str, *, sigil: str = ""
) -> Iterator[Completion]:
    """The candidates starting with `word`, replacing it and any `sigil` typed before it."""
    for text, meta in candidates:
        if text.startswith(word.lower()):
            yield Completion(text, start_position=-len(sigil + word), display_meta=meta)


def _proposed_claim_ids(snapshot: CompletionSnapshot) -> list[tuple[str, str]]:
    return [(cid, status) for cid, status in snapshot.claim_ids if status == ClaimStatus.PROPOSED]


SESSION_COMMANDS: tuple[SessionCommand, ...] = (
    SessionCommand(
        "/leads",
        "[state]",
        f"List leads (filter: {'|'.join(LEAD_FILTERS)})",
        leads_command,
        candidates=lambda _snapshot, _before: LEAD_FILTERS.items(),
    ),
    SessionCommand(
        "/approve",
        "<ids>",
        "Approve one or more leads or ranges",
        approve_command,
        hint="e.g. /approve l1 l3-l7",
        candidates=lambda snapshot, _before: snapshot.lead_ids,
        repeats=True,
    ),
    SessionCommand(
        "/dismiss",
        "<ids>",
        "Dismiss proposed or approved leads or ranges",
        dismiss_command,
        hint="e.g. /dismiss l1 l3-l7",
        candidates=lambda snapshot, _before: snapshot.lead_ids,
        repeats=True,
    ),
    SessionCommand(
        "/auto",
        f"[{'|'.join(AUTO_POLICIES)}]",
        "Show or change the auto-approve policy for this session only",
        auto_command,
        candidates=lambda _snapshot, _before: AUTO_POLICIES.items(),
    ),
    SessionCommand(
        "/run",
        "<specialist> <ids>",
        "Create and approve a lead as analyst for one or more entities or ranges",
        run_command,
        hint="e.g. /run infra-mapper e1 e3-e7",
        candidates=lambda snapshot, before: (
            snapshot.entity_ids if before else ((s, "specialist") for s in snapshot.specialists)
        ),
        repeats=True,
    ),
    SessionCommand(
        "/jobs",
        "[<lead-id>]",
        "List jobs or show progress and evidence for one lead",
        jobs_command,
        candidates=lambda snapshot, _before: snapshot.lead_ids,
    ),
    SessionCommand(
        "/cancel",
        "<lead-id>",
        "Cancel a running job and return its lead to approved",
        cancel_command,
        candidates=lambda snapshot, _before: ((lid, "active") for lid in snapshot.active_lead_ids),
    ),
    SessionCommand(
        "/entity",
        "<entity-id>",
        "Show an entity's details, relations and evidence",
        entity_command,
        candidates=lambda snapshot, _before: snapshot.entity_ids,
    ),
    SessionCommand(
        "/seed",
        "<type:value|entity-id>",
        "Add a seed to this investigation, typed or by a confirmed entity's ID",
        seed_command,
        candidates=lambda snapshot, before: () if before else snapshot.entity_ids,
        repeats=True,
    ),
    SessionCommand(
        "/claims",
        f"[{'|'.join(CLAIM_FILTERS)}|<claim-id>|<lead-id>]",
        "List proposed claims, filter by decision or lead, or inspect a claim",
        claims_command,
        candidates=lambda snapshot, _before: (
            *CLAIM_FILTERS.items(),
            *snapshot.lead_ids,
            *snapshot.claim_ids,
        ),
    ),
    SessionCommand(
        "/confirm",
        "<claim-id>",
        "Confirm a proposed claim and start no work; same_as previews the merge first",
        confirm_command,
        hint="one claim at a time",
        candidates=lambda snapshot, _before: _proposed_claim_ids(snapshot),
    ),
    SessionCommand(
        "/reject",
        "<ids> [reason]",
        "Reject IDs or ranges (c1 c3-c7). Use -- before a reason starting with an ID",
        reject_command,
        candidates=lambda snapshot, before: (
            _proposed_claim_ids(snapshot) if all(map(is_id_argument, before)) else ()
        ),
        repeats=True,
        free_text=True,
    ),
    SessionCommand(
        "/usage",
        f"[{'|'.join(USAGE_VIEWS)}|<lead-id>]",
        "Show LLM calls and tokens by role, by endpoint and model or for one lead, or adapter runs",
        usage_command,
        candidates=lambda snapshot, _before: (*USAGE_VIEWS.items(), *snapshot.lead_ids),
    ),
    SessionCommand(
        "/status",
        "",
        "Show investigation status, models, specialists, leads, usage and proposed claims",
        status_command,
    ),
    SessionCommand(
        "/find",
        "[text]",
        "Search the transcript (also ctrl+f); ↑/↓ step through matches, esc returns",
        find_command,
        free_text=True,
    ),
    SessionCommand("/help", "", "Show available commands", help_command),
    SessionCommand(
        "/quit",
        "",
        "Exit the session (asks before cancelling running jobs)",
        quit_command,
    ),
)
"""Every session command, in the order help and completion show them."""
