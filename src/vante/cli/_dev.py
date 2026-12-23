"""`vante dev`: hidden commands for developing vante. Only the package's `__init__` imports this."""

import asyncio
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text

from vante.adapters.run import AdapterRunRequest
from vante.approvals import LEAD_AGENT, ProviderGate, provider_use, trusted_providers
from vante.blackboard import FinishedLead
from vante.cli._configuration import config_dirs, load_blackboard, load_capabilities
from vante.cli._dependencies import Dependencies
from vante.cli._output import echo, echo_entities, echo_proposals, fail, parse_id_argument
from vante.config import ModelRole, setting_source
from vante.project import INVESTIGATIONS_DIR, choose_investigation, find_project, project_lock
from vante.runner import AdapterRunner, AdapterRunResult
from vante.schema import IdKind
from vante.specialists import AdapterState, load_specialists
from vante.store import LeadState, Store

dev = typer.Typer(no_args_is_help=True, help="Commands for developing vante.")


@dev.command("run")
def dev_run(
    ctx: typer.Context,
    adapter: Annotated[str, typer.Argument(help="The adapter to run, e.g. dns or subfinder.")],
    entity: Annotated[
        str, typer.Argument(help="The vante ID of the entity to run it on, e.g. e1.")
    ],
    investigation: Annotated[
        str | None,
        typer.Option(
            "--inv",
            help="The investigation to record the run in. Defaults to the one you are in, "
            "or the project's only one.",
        ),
    ] = None,
) -> None:
    """Run an adapter, native or container, against an entity and store what it returns."""
    dependencies = Dependencies.of(ctx)
    entity_id = parse_id_argument(entity, IdKind.ENTITY)
    project = find_project(Path.cwd())

    async def _run() -> tuple[str, AdapterRunResult]:
        async with project_lock(project):
            name = await choose_investigation(project, Path.cwd(), investigation)
            registry = dependencies.registry()
            # A run outside any lead proposes leads for what it created (ADR-0023).
            blackboard = await load_blackboard(
                dependencies, registry, project, project / INVESTIGATIONS_DIR / name
            )
            async with await Store.open(project) as store:
                runner = AdapterRunner(
                    project=project,
                    store=store,
                    registry=registry,
                    containers=dependencies.containers,
                    blackboard=blackboard,
                    transport=dependencies.transport,
                )
                result = await runner.run(
                    AdapterRunRequest(adapter=adapter, entities=(entity_id,), investigation=name)
                )
            return name, result

    name, result = asyncio.run(_run())
    target = result.input
    typer.echo(
        f"Ran {adapter} on {target.id} ({target.type} {target.value}) in investigation {name}: "
        f"evidence {result.summary.evidence}"
    )
    if result.new_entities:
        typer.echo("New entities:")
        echo_entities(result.new_entities)
    if result.merged_entities:
        typer.echo("Merged into known entities:")
        echo_entities(result.merged_entities)
    if not result.new_entities and not result.merged_entities:
        typer.echo("It found no entities.")
    for outcome in result.summary.outcomes:
        if outcome.total is not None:
            typer.echo(
                f"The list for {outcome.subject} is incomplete: the source has "
                f"{outcome.total:,} matches."
            )
    echo_proposals(result.proposals)


@dev.command("specialists")
def dev_specialists(ctx: typer.Context) -> None:
    """Print each specialist's status, effective allowlists and unavailable adapters."""
    dependencies = Dependencies.of(ctx)
    project, investigation = config_dirs()
    _, found = asyncio.run(
        load_capabilities(dependencies, dependencies.registry(), project, investigation)
    )

    table = Table(show_edge=False)
    for column in ("Specialist", "Status", "Accepts", "Proposing", "Runnable", "Unavailable"):
        table.add_column(column, no_wrap=column == "Specialist")

    for entry in found:
        status = (
            "enabled" if entry.enabled else f"disabled ({entry.disabled_reason or 'unavailable'})"
        )
        accepts = ", ".join(sorted(t.value for t in entry.effective_accepts)) or "-"
        proposing = (
            ", ".join(
                f"{a.name} (not pulled)" if a.state is AdapterState.PULLABLE else a.name
                for a in entry.proposing_allowlist
            )
            or "-"
        )
        # Outside a session, the allowlist for starting is the runnable adapters.
        runnable = ", ".join(a.name for a in entry.starting_allowlist) or "-"
        unavailable = (
            "; ".join(
                f"{a.name} ({a.reason})"
                for a in entry.adapters
                if a.state is AdapterState.UNAVAILABLE
            )
            or "-"
        )
        table.add_row(
            Text(entry.specialist.name),
            Text(status),
            Text(accepts),
            Text(proposing),
            Text(runnable),
            Text(unavailable),
        )
    Console().print(table)


@dev.command("lead")
def dev_lead(
    ctx: typer.Context,
    lead: Annotated[
        str,
        typer.Argument(help="The vante ID of an approved lead to run, e.g. l1."),
    ],
) -> None:
    """Run one approved lead to completion and print its specialist report."""
    dependencies = Dependencies.of(ctx)
    # Lazy import keeps non-agent CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import LeadDispatcher, OpenProject, Surroundings, open_checkpointer

    lead_id = parse_id_argument(lead, IdKind.LEAD)
    project = find_project(Path.cwd())

    async def _run() -> FinishedLead:
        async with (
            project_lock(project),
            await Store.open(project) as store,
            open_checkpointer(project) as checkpointer,
        ):
            registry = dependencies.registry()
            specialists = load_specialists(dependencies.specialists_dir, registry)
            dispatcher = LeadDispatcher(
                OpenProject(project=project, store=store, checkpointer=checkpointer),
                Surroundings(
                    registry=registry,
                    specialists=specialists,
                    containers=dependencies.containers,
                    transport=dependencies.transport,
                    network=dependencies.network,
                ),
            )
            return await dispatcher.run_lead(lead_id)

    finished = asyncio.run(_run())

    if finished.lead.state is LeadState.FAILED:
        echo_proposals(finished.proposals)
        fail(finished.lead.error or f"lead {lead_id} failed")
    if finished.lead.result_summary is not None and finished.lead.result_summary:
        echo(finished.lead.result_summary)
    echo_proposals(finished.proposals)


class _StreamedReply:
    """The lead agent's reply, printed as it arrives."""

    def __init__(self) -> None:
        self.started = False
        self._mid_line = False

    def write(self, chunk: str) -> None:
        if chunk:
            typer.echo(chunk, nl=False)
            self.started = True
            self._mid_line = not chunk.endswith("\n")

    def end_line(self) -> None:
        if self._mid_line:
            typer.echo()


@dev.command("chat")
def dev_chat(
    ctx: typer.Context,
    investigation: Annotated[
        str,
        typer.Argument(help="The investigation to chat in, e.g. acme."),
    ],
    text: Annotated[
        str,
        typer.Argument(help="The message to send to the lead agent."),
    ],
) -> None:
    """Run one lead-agent chat turn in `investigation` and print the reply."""
    dependencies = Dependencies.of(ctx)
    # Lazy imports keep non-agent CLI commands free of LangChain and LangGraph (ADR-0005).
    from vante.agents import (
        ChatTurnResult,
        LeadAgentError,
        ReportTurnResult,
        TurnCallbacks,
        TurnSetup,
        chat_turn,
        open_checkpointer,
    )

    if not text.strip():
        fail("chat message must not be blank")

    reply = _StreamedReply()

    def on_report(report: ReportTurnResult) -> None:
        if report.summary:
            echo(report.summary)
        echo_proposals(report.proposed_leads)

    try:
        project = find_project(Path.cwd())

        async def _run() -> ChatTurnResult:
            async with (
                project_lock(project),
                await Store.open(project) as store,
                open_checkpointer(project) as checkpointer,
            ):
                await store.get_investigation(investigation)
                inv_dir = project / INVESTIGATIONS_DIR / investigation
                config, capabilities = await load_capabilities(
                    dependencies, dependencies.registry(), project, inv_dir
                )
                # Unattended: no one can approve a provider here, so the gate fails closed.
                await ProviderGate(project, trusted=trusted_providers(config)).clear(
                    provider_use(
                        config,
                        ModelRole.LEAD,
                        purpose=LEAD_AGENT,
                        source=lambda key: setting_source(
                            key, project_dir=project, investigation_dir=inv_dir
                        ),
                    )
                )
                setup = TurnSetup(
                    store=store,
                    investigation=investigation,
                    capabilities=capabilities,
                    config=config,
                    checkpointer=checkpointer,
                )
                callbacks = TurnCallbacks(on_text=reply.write, on_report=on_report)
                try:
                    return await chat_turn(setup, text, callbacks)
                except ValueError as error:  # how the LLM client reports a provider's error reply
                    raise LeadAgentError(str(error)) from error

        result = asyncio.run(_run())
    finally:
        reply.end_line()

    if not reply.started and result.reply:
        echo(result.reply)
    echo_proposals(result.proposed_leads)
