"""Opening an investigation's session: the lock, databases, dispatcher and panel around it."""

from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import override

import httpcore2
import httpx2
from prompt_toolkit.history import FileHistory
from rich.console import Console

from vante.adapters.images import download_size
from vante.adapters.registry import Registry, bundled_registry
from vante.agents import LeadDispatcher, observe_thinking, observe_tokens, open_checkpointer
from vante.approvals import LEAD_AGENT, ProviderGate, ProviderUse, provider_use, trusted_providers
from vante.blackboard import FinishedLead
from vante.config import AutoApprovePolicy, ModelRole, load_config, setting_source
from vante.container_runner import ContainerCli, DockerCli
from vante.panel import SessionApp, SessionDriver, run_app
from vante.project import INVESTIGATIONS_DIR, choose_investigation, project_lock
from vante.providers import models_in_use
from vante.redaction import sync_redactor
from vante.schema import VanteId
from vante.session._commands import VanteCompleter
from vante.session._rendering import redact, redacted_line
from vante.session._session import ChatHandler, LeadFinishedHandler, Session, SessionOpenedHandler
from vante.specialists import Specialist, SpecialistCapabilities, specialist_capabilities
from vante.store import Store
from vante.transcript import SavedTranscript, Transcripts

HISTORY_NAME = ".history"
"""Per-investigation REPL history filename under `<project>/investigations/<name>/`."""

SAVED_TRANSCRIPT_NAME = "transcript.txt"
"""Per-investigation saved transcript filename under `<project>/investigations/<name>/`."""


class RedactingFileHistory(FileHistory):
    """A `FileHistory` that redacts configured secrets before saving to disk (ADR-0014)."""

    @override
    def append_string(self, string: str) -> None:
        super().append_string(redact(string))

    @override
    def store_string(self, string: str) -> None:
        super().store_string(redact(string))


def _stopped_saving(path: Path, error: OSError) -> str:
    return f"Stopped saving the transcript to {path}: {error.strerror or error}"


async def run_session(
    project: Path,
    investigation: str | None = None,
    *,
    cwd: Path | None = None,
    registry: Registry | None = None,
    containers: ContainerCli | None = None,
    specialists: Mapping[str, Specialist] | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    network: httpcore2.AsyncNetworkBackend | None = None,
    llm_network: httpcore2.NetworkBackend | None = None,
    driver: SessionDriver | None = None,
    on_chat: ChatHandler | None = None,
    on_lead_finished: LeadFinishedHandler | None = None,
    on_open: SessionOpenedHandler | None = None,
    unattended: bool = False,
) -> None:
    """Open an interactive session for `investigation` inside `project`.

    Holds the project lock (recovering any leads left `running`), resolves `investigation`
    if omitted, opens the store and checkpointer, starts the `LeadDispatcher`, and runs
    the bottom panel until exit. On exit, active jobs are cancelled (containers
    killed, leads returned to `approved`), the session summary prints on the normal
    screen, the databases close, the WAL is checkpointed, and the lock is released.

    `on_open` gets the session once it is built, before it starts. A `driver` that acts as
    the analyst without a terminal, such as the north-star eval's, reads its state there.
    Unattended sessions cannot grant new provider approvals.
    """
    project = project.resolve()

    async with project_lock(project) as lock:
        resolved_inv = await choose_investigation(
            project,
            project if cwd is None else cwd,
            investigation,
            usage_hint="pass its name to `vante open <name>`",
        )
        inv_dir = project / INVESTIGATIONS_DIR / resolved_inv
        async with (
            await Store.open(project) as store,
            open_checkpointer(project) as checkpointer,
        ):
            config = load_config(project_dir=project, investigation_dir=inv_dir)
            sync_redactor(config)

            reg = bundled_registry() if registry is None else registry
            cli = DockerCli(config.container.cli) if containers is None else containers

            def source(key: str) -> str | None:
                return setting_source(key, project_dir=project, investigation_dir=inv_dir)

            caps = await specialist_capabilities(
                config,
                reg,
                cli,
                specialists=specialists,
                source=source,
            )

            inv_dir.mkdir(parents=True, exist_ok=True)
            completer = VanteCompleter()
            history = RedactingFileHistory(str(inv_dir / HISTORY_NAME))
            session_ref: list[Session] = []

            def stop_saving(error: OSError) -> None:
                # Only the view: the file is what failed.
                panel.transcript.notice(redacted_line(_stopped_saving(saved.path, error), "yellow"))

            saved = SavedTranscript(inv_dir / SAVED_TRANSCRIPT_NAME, on_error=stop_saving)

            def current_policy() -> AutoApprovePolicy:
                return session_ref[0].policy if session_ref else config.auto_approve

            async def handle_finish(finished: FinishedLead) -> None:
                if session_ref:
                    await session_ref[0].handle_lead_finished(finished)

            def handle_error(lead_id: VanteId, error: BaseException) -> None:
                if session_ref:
                    session_ref[0].handle_lead_error(lead_id, error)

            async def confirm_pull(name: str) -> bool:
                return await session_ref[0].questions.confirm_pull(
                    name, download_size(reg.images[name])
                )

            def update_capabilities(current: tuple[SpecialistCapabilities, ...]) -> None:
                session_ref[0].capabilities = current

            async def confirm_provider(use: ProviderUse) -> bool:
                return await session_ref[0].questions.confirm_provider(use)

            # One gate for the session: chat, report turns and every lead's specialist.
            gate = ProviderGate(
                project,
                trusted=trusted_providers(config),
                ask=None if unattended else confirm_provider,
            )
            lead_use = provider_use(config, ModelRole.LEAD, purpose=LEAD_AGENT, source=source)

            dispatcher = LeadDispatcher(
                on_capabilities=update_capabilities,
                confirm_pull=confirm_pull,
                project=project,
                store=store,
                checkpointer=checkpointer,
                config=config,
                registry=reg,
                containers=cli,
                specialists=specialists,
                auto_approve=current_policy,
                setting_source=source,
                transport=transport,
                network=network,
                llm_network=llm_network,
                provider_gate=gate,
                on_finish=handle_finish,
                on_error=handle_error,
            )

            panel = SessionApp(
                progress=dispatcher.progress,
                history=history,
                completer=completer,
                model=redact(config.models.lead or "no lead model"),
                investigation=redact(resolved_inv),
                policy=current_policy,
                interrupt=lambda: session_ref[0].interrupt(),
                status=lambda: session_ref[0].status(),
                queued=lambda: session_ref[0].queued(),
            )
            session = Session(
                project=project,
                investigation=resolved_inv,
                config=config,
                store=store,
                checkpointer=checkpointer,
                dispatcher=dispatcher,
                provider_gate=gate,
                lead_use=lead_use,
                llm_network=llm_network,
                capabilities=caps,
                models=models_in_use(
                    config,
                    {
                        cap.specialist.name: cap.specialist.model
                        for cap in caps
                        if cap.enabled and cap.specialist.model is not None
                    },
                ),
                transcript=Transcripts(panel.transcript, saved),
                panel=panel,
                completer=completer,
                on_chat=on_chat,
                on_lead_finished=on_lead_finished,
            )
            session_ref.append(session)
            if on_open is not None:
                on_open(session)

            started = False

            async def start() -> None:
                nonlocal started
                started = True
                with observe_tokens(panel.add_tokens), observe_thinking(session.thinking):
                    await session.show_start_summary(lock)
                    await session.run()

            async def print_summary() -> None:
                # Textual has left the alternate screen by now, so this lands on the normal one.
                if started:
                    console = Console(highlight=False, soft_wrap=True)
                    console.print(await session.session_summary())
                    if saved.error is None:
                        console.print(redacted_line(f"Transcript saved to {saved.path}", None))
                    else:
                        console.print(
                            redacted_line(_stopped_saving(saved.path, saved.error), "yellow")
                        )

            try:
                await (driver or run_app)(panel, start)
            except BaseException:
                with suppress(BaseException):  # the session's own error matters more
                    await print_summary()
                raise
            await print_summary()
