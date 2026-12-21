"""Running the north-star scenario: a new project, its seeds, and a session the oracle drives.

The session runs headless through `run_session`'s driver seam, as `vante open` would run it,
with the real models of the global config. The oracle analyst waits until the session is
idle: no lead queued or running, no chat or report turn under way and no report pending.
Then it decides every claim and proposed lead with the commands an analyst would type. When
it has confirmed something since it last spoke, it asks the lead agent what to follow next,
since confirming starts no work (ADR-0027). It stops when nothing is left to decide, or at
the round or time limit.

Every question the session asks is answered yes: the eval project approves the configured
providers, pulls images and makes the merges the oracle confirmed.
"""

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

import httpcore
import httpcore2
import httpx
import tomlkit
from rich.console import Console
from rich.text import Text
from textual import events
from textual.widgets import Static

from evals.north_star.ground_truth import GroundTruth
from evals.north_star.observation import Observation
from evals.north_star.oracle import Action, Decision, Oracle
from vante.adapters.registry import Registry, bundled_registry
from vante.agents import has_pending_reports
from vante.blackboard import Blackboard, load_blackboard
from vante.config import AutoApprovePolicy, Config, lead_model_advice, load_config
from vante.container_runner import ContainerCli, DockerCli
from vante.panel import SessionApp, SessionDriver
from vante.project import CONFIG_NAME, init_project, new_investigation
from vante.schema import VanteId
from vante.session import Session, run_session
from vante.specialists import Specialist
from vante.store import LeadState
from vante.transcript import BusyIndicator

INVESTIGATION = "north-star"
POLICY = AutoApprovePolicy.PASSIVE
MAX_DEPTH = 3
NEXT_STEPS = (
    "I have decided the open claims. Which leads should we follow next from what I "
    "confirmed? Propose them, or say there are none."
)
"""What the oracle analyst asks the lead agent after confirming claims."""
TRANSCRIPT_NAME = "north-star-transcript.txt"
"""The session's transcript, as it scrolled by, in the project directory."""

_SCREEN = (160, 48)
_POLL = 0.1
_IDLE_CHECKS = 5
"""How many polls in a row the session must look idle before the oracle decides."""
_ANSWER_AGAIN = 1.0
"""Seconds before an unanswered question is answered again; the panel drops keys typed
before it showed the question."""


class EvalError(Exception):
    """The eval can't run: its project, config or ground truth isn't usable."""


@dataclass
class EvalRun:
    """What happened while the oracle drove the session."""

    rounds: int = 0
    stopped: str = ""
    reasons: dict[VanteId, str] = field(default_factory=dict)
    """Each oracle decision's reason, by claim or lead."""
    models: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class World:
    """What the session runs against; each `None` is vante's own, as `vante open` uses."""

    registry: Registry | None = None
    containers: ContainerCli | None = None
    specialists: Mapping[str, Specialist] | None = None
    transport: httpx.AsyncBaseTransport | None = None
    network: httpcore.AsyncNetworkBackend | None = None
    llm_network: httpcore2.NetworkBackend | None = None


async def create_project(project: Path, truth: GroundTruth, world: World | None = None) -> Config:
    """Create the eval project with the passive policy and depth cap, and the investigation
    with the ground truth's seeds. Refuses a directory that already holds a project."""
    await init_project(project)
    config_path = project / CONFIG_NAME
    document = tomlkit.parse(config_path.read_text(encoding="utf-8"))
    document["auto_approve"] = POLICY.value
    document["blackboard"] = {"max_depth": MAX_DEPTH}
    config_path.write_text(tomlkit.dumps(document), encoding="utf-8")
    config = load_config(project_dir=project)
    if config.auto_approve is not POLICY or config.blackboard.max_depth != MAX_DEPTH:
        raise EvalError(
            f"the eval needs auto_approve = {POLICY.value!r} and [blackboard] max_depth = "
            f"{MAX_DEPTH}; unset the VANTE_* variables that override them"
        )
    if config.models.lead is None:
        raise EvalError(f"the eval needs a lead model: {lead_model_advice()}")

    world = World() if world is None else world

    async def blackboard() -> Blackboard:
        registry = bundled_registry() if world.registry is None else world.registry
        cli = DockerCli(config.container.cli) if world.containers is None else world.containers
        return await load_blackboard(config, registry, cli, specialists=world.specialists)

    purpose = truth.purpose or "Who is behind " + ", ".join(s.value for s in truth.seeds) + "?"
    await new_investigation(
        project,
        INVESTIGATION,
        [s.ref for s in truth.seeds],
        purpose=purpose,
        blackboard=blackboard,
    )
    return config


async def drive(
    project: Path,
    truth: GroundTruth,
    *,
    world: World | None = None,
    max_rounds: int = 50,
    time_limit: float | None = None,
    log: Callable[[str], None] = lambda line: print(line, file=sys.stderr),
) -> EvalRun:
    """Open the eval investigation and let the oracle analyst drive it to the end."""
    world = World() if world is None else world
    analyst = _Analyst(Oracle(truth), max_rounds=max_rounds, time_limit=time_limit, log=log)
    with (project / TRANSCRIPT_NAME).open("a", encoding="utf-8") as transcript:
        await run_session(
            project,
            INVESTIGATION,
            registry=world.registry,
            containers=world.containers,
            specialists=world.specialists,
            transport=world.transport,
            network=world.network,
            llm_network=world.llm_network,
            driver=analyst.driver(transcript),
            on_open=analyst.opened,
        )
    return analyst.run


class _Analyst:
    """The oracle analyst at a headless session."""

    def __init__(
        self,
        oracle: Oracle,
        *,
        max_rounds: int,
        time_limit: float | None,
        log: Callable[[str], None],
    ) -> None:
        self.oracle = oracle
        self.max_rounds = max_rounds
        self.time_limit = time_limit
        self.log = log
        self.run = EvalRun()
        self._session: Session | None = None
        self._tried: dict[VanteId, int] = {}

    def opened(self, session: Session) -> None:
        self._session = session
        self.run.models = tuple(f"{m.reference} for {', '.join(m.users)}" for m in session.models)

    def driver(self, transcript: TextIO) -> SessionDriver:
        async def run(panel: SessionApp, start: Callable[[], Awaitable[None]]) -> None:
            # Textual's headless test harness, as tests/fake_terminal.py uses: unlike a bare
            # `run_async`, it runs the app in a task of its own, which questions wait on.
            async with panel.run_test(size=_SCREEN):
                await self._attend(panel, start, transcript)

        return run

    async def _attend(
        self, panel: SessionApp, start: Callable[[], Awaitable[None]], transcript: TextIO
    ) -> None:
        """Run the session while watching its screen and deciding as the analyst."""
        session = asyncio.ensure_future(start())
        watch = asyncio.create_task(_watch(panel, transcript))
        decide = asyncio.create_task(self._decide_until_done(panel))
        try:
            await asyncio.wait({session, decide}, return_when=asyncio.FIRST_COMPLETED)
            if decide.done():
                decide.result()
            await session
        finally:
            for task in (watch, decide, session):
                task.cancel()
            await asyncio.gather(watch, decide, session, return_exceptions=True)

    async def _decide_until_done(self, panel: SessionApp) -> None:
        session = self._session
        if session is None:
            raise EvalError("the session never opened")
        try:
            async with asyncio.timeout(self.time_limit):
                self.run.stopped = await self._rounds(session)
        except TimeoutError:
            self.run.stopped = f"time limit of {self.time_limit:g}s reached"
        self.log(f"Stopped: {self.run.stopped}.")
        _type(panel, "/quit")

    async def _rounds(self, session: Session) -> str:
        confirmed = False
        while True:
            await _settle(session)
            decisions = await self._round(session)
            if decisions:
                self.run.rounds += 1
                confirmed = confirmed or any(d.action is Action.CONFIRM for d in decisions)
                self.log(f"Round {self.run.rounds}: {_tally(decisions)}.")
                if self.run.rounds >= self.max_rounds:
                    return f"round limit of {self.max_rounds} reached"
                continue
            if not confirmed:
                return "nothing left to decide"
            confirmed = False
            self.log("Asking the lead agent for next steps.")
            await session.handle_line(NEXT_STEPS)

    async def _round(self, session: Session) -> list[Decision]:
        """Decide every claim, waiting for claims a claim depends on, then every lead."""
        made: list[Decision] = []
        while True:
            seen = await Observation.read(session.store, session.investigation)
            batch = [
                decision
                for claim in seen.snapshot.claims
                if claim.id not in self._tried
                and (decision := self.oracle.decide_claim(claim, seen)) is not None
            ]
            if not batch:
                break
            for decision in batch:
                await self._carry_out(session, decision)
            made += batch
        seen = await Observation.read(session.store, session.investigation)
        for lead in seen.leads:
            tries = self._tried.get(lead.id, 0)
            if lead.state is not LeadState.PROPOSED or tries > 1:
                continue
            decision = self.oracle.decide_lead(lead, seen, allow_active=session.config.allow_active)
            if decision is None:
                continue
            if tries and decision.action is Action.APPROVE:
                # The session didn't take the approval, e.g. the lead's scope widened.
                decision = Decision(Action.DISMISS, lead.id, "the session refused to approve it")
            await self._carry_out(session, decision)
            made.append(decision)
        return made

    async def _carry_out(self, session: Session, decision: Decision) -> None:
        self._tried[decision.subject] = self._tried.get(decision.subject, 0) + 1
        self.run.reasons[decision.subject] = decision.reason
        session.transcript.analyst_message(Text(decision.command), command=True)
        await session.handle_line(decision.command)


async def _settle(session: Session) -> None:
    """Wait until no lead is queued or running, no turn is under way and no report waits."""
    calm = 0
    while calm < _IDLE_CHECKS:
        await asyncio.sleep(_POLL)
        idle = (
            not session.dispatcher.active_leads()
            and not session.status()
            and not session.queued()
            and not await has_pending_reports(session.store, session.investigation)
        )
        calm = calm + 1 if idle else 0


def _tally(decisions: list[Decision]) -> str:
    counts = {action: sum(d.action is action for d in decisions) for action in Action}
    return ", ".join(f"{n} {action.value}" for action, n in counts.items() if n)


def _type(panel: SessionApp, line: str) -> None:
    """Type `line` and Enter into the bottom panel."""
    panel.post_message(events.Paste(line))
    panel.post_message(events.Key("enter", "\r"))


async def _watch(panel: SessionApp, transcript: TextIO) -> None:
    """Copy the transcript to `transcript` as it grows, and answer yes to every question."""
    console = Console(file=transcript, width=_SCREEN[0], no_color=True, highlight=False)
    printed: set[Static] = set()
    answered = 0.0
    while True:
        # The transcript keeps only its latest entries, so remember the printed ones.
        for entry in panel.transcript.query(Static):
            if isinstance(entry, BusyIndicator) or entry in printed:
                continue
            console.print(entry.content)
            printed.add(entry)
        transcript.flush()
        editor = panel.query_one("#editor", Static)
        if editor.has_class("question") and time.monotonic() - answered > _ANSWER_AGAIN:
            answered = time.monotonic()
            console.print(f"(The oracle analyst answers yes to: {editor.content})", markup=False)
            panel.post_message(events.Key("y", "y"))
            panel.post_message(events.Key("enter", "\r"))
        await asyncio.sleep(_POLL)
