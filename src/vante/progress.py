"""In-memory progress of the lead dispatcher's jobs (ADR-0036).

Each lead dispatcher owns one `JobProgress`: the jobs it has queued or is running, and
the job steps of each running job. Nothing here is persisted. A finished lead's adapter
runs come from its evidence instead.

The specialist and the adapter runners report job steps through `track_step` without
a reference to the dispatcher: `JobProgress.running` binds the running lead to the
dispatcher task's context, which ToolNode and the adapter runs inherit. Outside a
dispatched job, `track_step` does nothing.
"""

import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from vante.adapters.base import InputEntity
from vante.redaction import process_redactor
from vante.schema import VanteId
from vante.store import AdapterRun, Lead, Store, StoredEntity

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class JobStep:
    """One model call, tool call or adapter run in a job, from its start to its finish."""

    name: str
    started_at: datetime
    finished_at: datetime | None = None
    subjects: tuple[str, ...] = ()
    egress: str | None = None
    """The adapter run's egress label; `None` for a tool call."""
    exit_status: int | None = None
    failed: bool = False


@dataclass(frozen=True)
class Job:
    """A snapshot of one job. `started_at` is `None` while the job is queued."""

    lead_id: VanteId
    specialist: str = ""
    subjects: tuple[str, ...] = ()
    started_at: datetime | None = None
    steps: tuple[JobStep, ...] = ()
    previous_runs: tuple[VanteId, ...] = ()


@dataclass
class StepOutcome:
    """What the code inside `track_step` learns about its job step before it finishes."""

    exit_status: int | None = None
    failed: bool = False


def format_job(job: Job, now: datetime) -> str:
    """The job as one line for the bottom panel, elapsed against `now`."""
    if job.started_at is None:
        return f"{job.lead_id} · queued"
    current = next((s for s in reversed(job.steps) if s.finished_at is None), None)
    parts = [f"{job.lead_id} {job.specialist}"]
    if job.subjects:
        first = _one_line(job.subjects[0])
        more = len(job.subjects) - 1
        parts.append(f"{first} +{more}" if more else first)
    if current is not None and current.name == "model_call":
        parts.append(f"✻ Thinking… {_elapsed(current.started_at, now)}")
    else:
        action = current.name.replace("_", " ") if current is not None else "running"
        parts += [_elapsed(job.started_at, now), action]
    return " · ".join(parts)


class JobProgress:
    """The jobs of one lead dispatcher, as immutable snapshots.

    A job is queued from the dispatcher's `start` until its lead is `running`, and leaves
    as soon as the lead is finished or the job ends early. Listeners are called with no
    arguments after every change and read `jobs()` or `rows()`. A failing listener is
    logged and never affects the job.
    """

    def __init__(self) -> None:
        self._jobs: dict[VanteId, Job] = {}
        self._listeners: list[Callable[[], None]] = []

    def jobs(self) -> tuple[Job, ...]:
        """Every queued or running job, in the order the dispatcher started them."""
        return tuple(self._jobs.values())

    def job(self, lead_id: VanteId) -> Job | None:
        return self._jobs.get(lead_id)

    def rows(self, now: datetime) -> tuple[str, ...]:
        """One `format_job` line per job."""
        return tuple(format_job(job, now) for job in self._jobs.values())

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call `listener` after every change until the returned function is called."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def queue(self, lead_id: VanteId) -> None:
        """Track `lead_id` as queued: the dispatcher has a task for it that hasn't started."""
        self._update(Job(lead_id))

    def remove(self, lead_id: VanteId) -> None:
        """Stop tracking `lead_id`, if it is tracked."""
        if self._jobs.pop(lead_id, None) is not None:
            self._notify()

    @contextmanager
    def running(self, lead: Lead, subjects: Sequence[StoredEntity]) -> Generator[None]:
        """Track the now running `lead` on its resolved `subjects`, and collect the job
        steps that `track_step` reports inside the block."""
        self._update(
            Job(
                lead.id,
                lead.specialist,
                _values(subjects),
                lead.started_at,
                previous_runs=lead.runs,
            )
        )
        token = _current.set((self, lead.id))
        try:
            yield
        finally:
            _current.reset(token)

    def _start_step(self, lead_id: VanteId, step: JobStep) -> None:
        if (job := self._jobs.get(lead_id)) is not None:
            self._update(replace(job, steps=(*job.steps, step)))

    def _finish_step(self, lead_id: VanteId, step: JobStep, outcome: StepOutcome) -> None:
        job = self._jobs.get(lead_id)
        if job is None or not any(s is step for s in job.steps):
            return
        finished = replace(
            step,
            finished_at=datetime.now(UTC),
            exit_status=outcome.exit_status,
            failed=outcome.failed,
        )
        self._update(replace(job, steps=tuple(finished if s is step else s for s in job.steps)))

    def _update(self, job: Job) -> None:
        self._jobs[job.lead_id] = job
        self._notify()

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                _log.exception("A job progress listener failed")


_current: ContextVar[tuple[JobProgress, VanteId] | None] = ContextVar(
    "vante_job_progress", default=None
)


@contextmanager
def track_step(
    name: str, inputs: Sequence[InputEntity] = (), egress: str | None = None
) -> Generator[StepOutcome]:
    """Report a job step of the running job: its start now, its finish when the block exits.

    Overlapping job steps each finish their own entry. An exception, cancellation
    included, marks the job step failed and propagates.
    """
    outcome = StepOutcome()
    current = _current.get()
    if current is None:
        yield outcome
        return
    progress, lead_id = current
    step = JobStep(name, datetime.now(UTC), subjects=_values(inputs), egress=egress)
    progress._start_step(lead_id, step)
    try:
        yield outcome
    except BaseException:
        outcome.failed = True
        raise
    finally:
        progress._finish_step(lead_id, step, outcome)


def _values(entities: Sequence[StoredEntity | InputEntity]) -> tuple[str, ...]:
    return tuple(process_redactor().redact_text(entity.value) for entity in entities)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _elapsed(start: datetime, end: datetime) -> str:
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


async def job_detail(store: Store, lead: Lead, progress: JobProgress) -> str:
    """The lead's job in full for `/jobs <lead-id>`.

    Live steps cover this attempt. Earlier attempts are available through evidence.
    """
    job = progress.job(lead.id)
    queued = job is not None and job.started_at is None
    elapsed = "-"
    if lead.started_at is not None and not queued:
        elapsed = _elapsed(lead.started_at, lead.finished_at or datetime.now(UTC))
    subjects = [f"{eid} ({(await store.get_entity(eid)).value})" for eid in lead.subjects]
    lines = [
        f"{lead.id} · {'queued' if queued else lead.state.value} · {lead.specialist}",
        f"Subjects: {', '.join(subjects)}",
        f"Elapsed: {elapsed}",
        f"Evidence: {len(lead.runs)}",
    ]
    runs = lead.runs
    if job is not None and job.steps:
        runs = job.previous_runs
        lines.append("Steps (UTC):")
        lines += [_step_line(step) for step in job.steps]
    if runs:
        lines.append("Adapter runs (UTC):")
        for evidence_id in runs:
            run = (await store.get_evidence(evidence_id)).record
            if isinstance(run, AdapterRun):
                lines.append(
                    f"  {run.started_at:%H:%M:%S}  {evidence_id} · {run.adapter} · "
                    f"exit {run.exit_status} · {run.egress}"
                )
    if lead.error is not None:
        lines.append(f"Error: {lead.error}")
    return "\n".join(lines)


def _step_line(step: JobStep) -> str:
    if step.finished_at is None:
        status = "running"
    elif step.exit_status is not None:
        status = f"exit {step.exit_status}"
    else:
        status = "failed" if step.failed else "done"
    parts = [step.name]
    if step.subjects:
        parts.append(", ".join(_one_line(s) for s in step.subjects))
    parts.append(status)
    if step.egress is not None:
        parts.append(step.egress)
    return f"  {step.started_at:%H:%M:%S}  " + " · ".join(parts)
