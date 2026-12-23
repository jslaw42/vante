"""Opening an investigation's session: the lock, databases, dispatcher and panel around it."""

from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import override

from prompt_toolkit.history import FileHistory
from rich.console import Console

from vante.adapters.registry import Registry, bundled_registry
from vante.agents import (
    OpenProject,
    Surroundings,
    observe_thinking,
    observe_tokens,
    open_checkpointer,
)
from vante.approvals import LEAD_AGENT, ProviderGate, provider_use, trusted_providers
from vante.config import Config, ModelRole, load_config, setting_source
from vante.container_runner import DockerCli
from vante.panel import SessionApp, SessionDriver, run_app
from vante.progress import JobProgress
from vante.project import INVESTIGATIONS_DIR, ProjectLock, choose_investigation, project_lock
from vante.providers import ModelInUse, models_in_use
from vante.redaction import sync_redactor
from vante.session._commands import VanteCompleter
from vante.session._model_notices import SessionModels
from vante.session._questions import Questions
from vante.session._rendering import Display, redact, redacted_line
from vante.session._session import (
    Session,
    SessionContext,
    SessionHost,
    SessionState,
    SessionView,
)
from vante.session._turns import Activity
from vante.specialists import SpecialistCapabilities, specialist_capabilities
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
    surroundings: Surroundings | None = None,
    host: SessionHost | None = None,
) -> None:
    """Open an interactive session for `investigation` inside `project`.

    Holds the project lock (recovering any leads left `running`), resolves `investigation`
    if omitted, opens the store and checkpointer, starts the `LeadDispatcher`, and runs
    the bottom panel until exit. On exit, active jobs are cancelled (containers
    killed, leads returned to `approved`), the session summary prints on the normal
    screen, the databases close, the WAL is checkpointed, and the lock is released.

    A `host` that acts as the analyst without a terminal, such as the north-star eval's,
    reads the session's state from what its `on_open` gets.
    """
    project = project.resolve()
    host = SessionHost() if host is None else host

    async with project_lock(project) as lock:
        name = await choose_investigation(
            project,
            project if cwd is None else cwd,
            investigation,
            usage_hint="pass its name to `vante open <name>`",
        )
        async with (
            await Store.open(project) as store,
            open_checkpointer(project) as checkpointer,
        ):
            opened = OpenProject(project=project, store=store, checkpointer=checkpointer)
            session = await _build_session(opened, name, surroundings or Surroundings(), host)
            if host.on_open is not None:
                host.on_open(session)
            await _run(session, lock, host.driver or run_app)


async def _build_session(
    opened: OpenProject, investigation: str, surroundings: Surroundings, host: SessionHost
) -> Session:
    """Build the session's parts, each from parts that are already there."""
    project = opened.project
    inv_dir = project / INVESTIGATIONS_DIR / investigation
    config = load_config(project_dir=project, investigation_dir=inv_dir)
    sync_redactor(config)
    registry = bundled_registry() if surroundings.registry is None else surroundings.registry
    containers = surroundings.containers
    if containers is None:
        containers = DockerCli(config.container.cli)

    def source(key: str) -> str | None:
        return setting_source(key, project_dir=project, investigation_dir=inv_dir)

    capabilities = await specialist_capabilities(
        config, registry, containers, specialists=surroundings.specialists, source=source
    )
    inv_dir.mkdir(parents=True, exist_ok=True)
    state = SessionState(policy=config.auto_approve, capabilities=capabilities)
    view = _build_view(inv_dir, config, state, registry)

    # One gate for the session: chat, report turns and every lead's specialist.
    gate = ProviderGate(
        project,
        trusted=trusted_providers(config),
        ask=None if host.unattended else view.questions.confirm_provider,
    )
    models = SessionModels(
        config=config,
        in_use=_models_in_use(config, capabilities),
        lead_use=provider_use(config, ModelRole.LEAD, purpose=LEAD_AGENT, source=source),
        gate=gate,
    )
    context = SessionContext(
        opened=opened,
        investigation=investigation,
        config=config,
        source=source,
        models=models,
        surroundings=replace(surroundings, registry=registry, containers=containers),
    )
    return Session(context, view, state, host)


def _build_view(
    inv_dir: Path, config: Config, state: SessionState, registry: Registry
) -> SessionView:
    progress = JobProgress()
    activity = Activity()
    completer = VanteCompleter()
    panel = SessionApp(
        progress=progress,
        history=RedactingFileHistory(str(inv_dir / HISTORY_NAME)),
        completer=completer,
        model=redact(config.models.lead or "no lead model"),
        investigation=redact(inv_dir.name),
        policy=lambda: state.policy,
        interrupt=activity.interrupt,
        status=activity.status,
        queued=activity.queued,
    )
    activity.subscribe(panel.redraw)
    path = inv_dir / SAVED_TRANSCRIPT_NAME

    def stop_saving(error: OSError) -> None:
        # Only the view: the file is what failed.
        panel.transcript.notice(redacted_line(_stopped_saving(path, error), "yellow"))

    saved = SavedTranscript(path, on_error=stop_saving)
    display = Display(Transcripts(panel.transcript, saved), allow_active=config.allow_active)
    return SessionView(
        panel=panel,
        completer=completer,
        display=display,
        questions=Questions(panel, display, registry),
        saved=saved,
        activity=activity,
        progress=progress,
    )


def _models_in_use(
    config: Config, capabilities: tuple[SpecialistCapabilities, ...]
) -> tuple[ModelInUse, ...]:
    overrides = {
        cap.specialist.name: cap.specialist.model
        for cap in capabilities
        if cap.enabled and cap.specialist.model is not None
    }
    return tuple(models_in_use(config, overrides))


async def _run(session: Session, lock: ProjectLock, driver: SessionDriver) -> None:
    """Run the session in the bottom panel and print its summary if it started."""
    panel = session.view.panel
    started = False

    async def start() -> None:
        nonlocal started
        started = True
        with observe_tokens(panel.add_tokens), observe_thinking(session.thinking):
            await session.show_start_summary(lock)
            await session.run()

    try:
        await driver(panel, start)
    except BaseException:
        if started:
            with suppress(BaseException):  # the session's own error matters more
                await _print_summary(session)
        raise
    if started:
        await _print_summary(session)


async def _print_summary(session: Session) -> None:
    # Textual has left the alternate screen by now, so this lands on the normal one.
    console = Console(highlight=False, soft_wrap=True)
    console.print(await session.session_summary())
    saved = session.view.saved
    if saved.error is None:
        console.print(redacted_line(f"Transcript saved to {saved.path}", None))
    else:
        console.print(redacted_line(_stopped_saving(saved.path, saved.error), "yellow"))
