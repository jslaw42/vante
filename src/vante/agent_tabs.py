"""The session's agent tabs and agent view: who is working, and on what (ADR-0036)."""

import time
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import override

from rich.console import Group, RenderableType
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.widgets import Static

from vante.progress import Job, JobStep, format_elapsed, one_line
from vante.schema import VanteId
from vante.transcript import FollowingScroll

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_FRAMES_PER_SECOND = 8
SPINNER_INTERVAL = 1 / _FRAMES_PER_SECOND

_GRAY = "#888888"
_LIVE = "cyan"

type _Mark = tuple[str, str]


def _spinner() -> _Mark:
    return _SPINNER[int(time.monotonic() * _FRAMES_PER_SECOND) % len(_SPINNER)], _LIVE


def _mark(job: Job) -> _Mark:
    if job.state == "running":
        return _spinner()
    return {"queued": ("○", _GRAY), "done": ("✓", "green"), "failed": ("✗", "red")}[job.state]


def tab_strip(
    jobs: Sequence[Job], opened: VanteId | None, *, lead_agent_busy: bool, width: int
) -> Text:
    """One line with a tab for the lead agent and one per job; `opened` is highlighted.

    Tabs name the specialists when they all fit in `width`, and only the lead IDs otherwise.
    If even those don't fit, the line shows the tabs around the open one, with `…` for the rest.
    """
    if not jobs:
        return Text()
    agent_mark = ("✻", _LIVE) if lead_agent_busy else ("·", _GRAY)
    agent_tab = _tab(agent_mark, "lead agent", opened=opened is None)

    def tabs(*, names: bool) -> list[Text]:
        labels = [f"{j.lead_id} {j.specialist}".rstrip() if names else str(j.lead_id) for j in jobs]
        return [
            agent_tab,
            *(
                _tab(_mark(job), label, opened=job.lead_id == opened)
                for job, label in zip(jobs, labels, strict=True)
            ),
        ]

    row = Text(no_wrap=True).join(tabs(names=True))
    if row.cell_len <= width:
        return row
    short = tabs(names=False)
    position = next((i for i, job in enumerate(jobs, 1) if job.lead_id == opened), 0)
    first = 0
    # One cell stays free for the `…` after the open tab.
    while first < position and sum(tab.cell_len for tab in short[first : position + 1]) >= width:
        first += 1
    row = Text(no_wrap=True).join(short[first:])
    if first:
        # In place of the first tab's padding.
        row = Text.assemble(("…", _GRAY), row[1:], no_wrap=True)
    row.truncate(width, overflow="ellipsis")
    return row


def _tab(mark: _Mark, label: str, *, opened: bool) -> Text:
    if opened:
        # Reversing the mark's own colour would turn it into a background.
        return Text(f" {mark[0]} {label} ", "reverse")
    return Text.assemble(" ", mark, f" {label} ")


class AgentView(FollowingScroll, can_focus=False):
    """One job in full, drawn over the transcript, which keeps its place underneath."""

    def __init__(self) -> None:
        super().__init__()
        self._content = Static()
        self._lead_id: VanteId | None = None
        self.display = False

    @override
    def compose(self) -> ComposeResult:
        yield self._content

    def show(self, job: Job | None, thought: str) -> None:
        """Draw `job` with its live reasoning, or uncover the transcript without one."""
        self.display = job is not None
        opened = None if job is None else job.lead_id
        if job is not None:
            self._content.update(_agent_view(job, thought, datetime.now(UTC)))
            if opened != self._lead_id:
                self.anchor()
        self._lead_id = opened


def _agent_view(job: Job, thought: str, now: datetime) -> RenderableType:
    head = Text.assemble(_mark(job), (f" {job.lead_id} {job.specialist}", "bold"))
    state: str = job.state
    if job.started_at is not None:
        state += f" · {format_elapsed(job.started_at, job.finished_at or now)}"
    head.append(f" · {state}", _GRAY)
    about = Table.grid(padding=(0, 2))
    about.add_column(style=_GRAY, no_wrap=True)
    about.add_column(overflow="fold")
    if job.subjects:
        about.add_row("Subjects", Text(", ".join(map(one_line, job.subjects))))
    if job.rationale:
        about.add_row("Rationale", Text(one_line(job.rationale)))
    parts: list[RenderableType] = [head, Text(), _indented(about)]
    if job.state == "queued":
        parts += [Text(), _indented(Text("Not started yet.", _GRAY))]
    if job.steps:
        parts += [Text(), *(_indented(_step(step, now)) for step in _shown(job.steps))]
    if job.finished_at is not None:
        parts += [Text(), _indented(_outcome(job))]
    elif thought:
        parts += [Text(), _indented(Text(thought, f"italic {_GRAY}"))]
    return Group(*parts)


def _indented(content: RenderableType) -> Padding:
    return Padding(content, (0, 0, 0, 2))


def _shown(steps: Sequence[JobStep]) -> list[JobStep]:
    """The steps without tool calls that only wrapped an adapter run, which says more."""
    runs = [step for step in steps if step.egress is not None]

    def wraps_a_run(step: JobStep) -> bool:
        return any(
            step.started_at <= run.started_at
            and (step.finished_at is None or run.started_at <= step.finished_at)
            for run in runs
        )

    return [s for s in steps if s.failed or s.name != "run_adapter" or not wraps_a_run(s)]


def _step(step: JobStep, now: datetime) -> Text:
    name = "thinking" if step.name == "model_call" else step.name.replace("_", " ")
    failed = step.failed or step.exit_status not in (None, 0)
    if step.finished_at is None:
        mark, style = _spinner(), ""
    else:
        mark, style = ("✗", "red") if failed else ("✓", _GRAY), _GRAY
    elapsed = format_elapsed(step.started_at, step.finished_at or now)
    row = Text.assemble(
        (f"{step.started_at.astimezone():%H:%M:%S}  ", _GRAY),
        mark,
        (f" {name:<18} {elapsed:>7}", style),
    )
    if step.exit_status not in (None, 0):
        row.append(f"  exit {step.exit_status}", "red")
    if step.egress is not None:
        row.append(f"  {step.egress}", _GRAY)
    row.no_wrap, row.overflow = True, "ellipsis"
    return row


def _outcome(job: Job) -> Text:
    if job.error is not None:
        return Text(f"Failed: {one_line(job.error)}", "red")
    counts = [
        f"{count} {noun}{'' if count == 1 else 's'}"
        for count, noun in ((job.proposals, "proposal"), (job.claims, "claim"))
        if count
    ]
    return Text(" · ".join(["Done", *counts]), "green")
