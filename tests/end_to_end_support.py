"""What the end-to-end tests of vante's own adapters and specialists share: fakes to run them
against, models that follow scripted plans, and a session driven from outside.

Each test file brings its own sources, the function that answers every request a native adapter
sends, and what the adapter images print if it runs any.
"""

import asyncio
import io
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, override

import httpx2
from fake_containers import FakeContainerCli, FakeRun
from fake_llm import RecordedCall, ScriptedCall, ScriptedChatModel, ScriptedTurn, graph_result
from fake_terminal import PanelOutput, Script
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatResult
from pydantic import Field, PrivateAttr, SkipValidation
from rich.console import Console

from vante.adapters.registry import Registry, bundled_adapters_dir, load_registry
from vante.agents import Surroundings
from vante.blackboard import Blackboard
from vante.config import load_config
from vante.schema import EntityType, VanteId
from vante.session import SessionHost, run_session
from vante.specialists import AdapterEnvironment, Specialist, definition, specialist_capabilities
from vante.specialists.definition import load_specialists
from vante.store import Claim, Lead, LeadState, Relation, Store

DIGEST = "ab" * 32
VERSION = "1.0.0"
IMAGES = (
    "archive-page",
    "egress-forwarder",
    "fetch-page",
    "maigret",
    "subfinder",
    "user-scanner",
)


def shipped_registry(tmp_path: Path) -> Registry:
    """vante's adapters, with every image pinned to a digest the fake container CLI has."""
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        + "".join(
            f'{name} = "ghcr.io/jslaw42/vante-adapter-{name}:{VERSION}-0123456789ab'
            f'@sha256:{DIGEST}"\n'
            for name in IMAGES
        )
    )
    return load_registry(adapters_dir=bundled_adapters_dir(), lock=lock)


def shipped_specialists(registry: Registry) -> Mapping[str, Specialist]:
    """The specialist definitions vante ships, read from the package, not the test fixtures."""
    return load_specialists(Path(definition.__file__).parent, registry)


@dataclass
class World:
    """The fakes a session runs against: vante's own adapters and specialists."""

    registry: Registry
    specialists: Mapping[str, Specialist]
    containers: FakeContainerCli
    transport: httpx2.MockTransport

    @classmethod
    def shipped(
        cls,
        tmp_path: Path,
        sources: Callable[[httpx2.Request], httpx2.Response],
        stdout: Callable[[FakeRun], bytes] | bytes = b"",
    ) -> "World":
        """vante's adapters and specialists. `sources` answers every request of a native
        adapter, and each image prints `stdout`."""
        registry = shipped_registry(tmp_path)
        return cls(
            registry=registry,
            specialists=shipped_specialists(registry),
            containers=FakeContainerCli(stdout=stdout),
            transport=httpx2.MockTransport(sources),
        )

    def surroundings(self) -> Surroundings:
        return Surroundings(
            registry=self.registry,
            specialists=self.specialists,
            containers=self.containers,
            transport=self.transport,
        )

    async def blackboard(self, project: Path) -> Blackboard:
        config = load_config(project_dir=project)
        caps = await specialist_capabilities(
            AdapterEnvironment(config, self.registry, self.containers), specialists=self.specialists
        )
        return Blackboard.from_config(config, caps)


# ---------------------------------------------------------------------------------------------
# Scripted models


@dataclass
class Seen:
    """What a specialist has been told so far: its subjects and its tools' answers."""

    subjects: dict[str, str]
    """`type: value` by vante ID."""
    results: list[Any]
    """Each tool answer, decoded from JSON where it is JSON, oldest first."""

    def subject(self, type_: str) -> str:
        return next(i for i, v in self.subjects.items() if v.startswith(f"{type_}: "))


type Step = ScriptedTurn | Callable[[Seen], ScriptedTurn]


def call(tool: str, **args: Any) -> ScriptedCall:
    return ScriptedCall(tool, args)


def turn(*calls: ScriptedCall) -> ScriptedTurn:
    return ScriptedTurn(tool_calls=calls)


def finish(report: str = "Done.") -> ScriptedTurn:
    return turn(call("finish", report=report))


def run_on(adapter: str, type_: str) -> Step:
    """Run `adapter` on the lead's subject of `type_`."""
    return lambda ctx: turn(call("run_adapter", name=adapter, entity_ids=[ctx.subject(type_)]))


def _decoded(message: ToolMessage) -> Any:
    try:
        return graph_result(message)
    except ValueError:
        return str(message.content)


class SpecialistModel(ScriptedChatModel):
    """Every specialist's model: each lead follows the next plan queued for its specialist.

    A step may be a function of what the lead has seen, for IDs only the run decides.
    """

    plans: SkipValidation[dict[str, list[list[Step]]]]
    prompts: SkipValidation[dict[str, str]]
    """Each specialist's prompt, which starts its system message."""
    _running: dict[str, list[Step]] = PrivateAttr(default_factory=dict)
    served: list[str] = Field(default_factory=list)
    """The lead ID of every call, recorded before any step is looked up."""

    @classmethod
    def of(
        cls, specialists: Mapping[str, Specialist], **plans: list[list[Step]]
    ) -> "SpecialistModel":
        return cls(
            script=[],
            plans={name.replace("_", "-"): queue for name, queue in plans.items()},
            prompts={name: s.prompt.strip() for name, s in specialists.items()},
        )

    @override
    def _next_result(self, messages: list[BaseMessage], kwargs: dict[str, Any]) -> ChatResult:
        system = next(str(m.content) for m in messages if isinstance(m, SystemMessage))
        [name] = [n for n, prompt in self.prompts.items() if system.startswith(prompt)]
        lead = re.search(r"^- Lead ID: (l\d+)$", system, re.M)
        assert lead is not None
        self.served.append(lead[1])
        if lead[1] not in self._running:
            queue = self.plans.get(name, [])
            assert queue, f"no plan left for {name} ({lead[1]})"
            self._running[lead[1]] = list(queue.pop(0))
        steps = self._running[lead[1]]
        assert steps, f"{lead[1]} ({name}) has no more steps"
        step = steps.pop(0)
        if isinstance(step, ScriptedTurn):
            reply = step
        else:
            subjects = dict(re.findall(r"^- (e\d+) \((\w+: .+)\)$", system, re.M))
            results = [_decoded(m) for m in messages if isinstance(m, ToolMessage)]
            reply = step(Seen(subjects, results))
        self.script = [reply]
        self._cursor = 0
        return super()._next_result(messages, kwargs)

    def unused(self) -> dict[str, int]:
        """The steps and plans no lead got to, by lead ID or specialist; empty when all ran."""
        left = {lead: len(steps) for lead, steps in self._running.items() if steps}
        return left | {name: len(queue) for name, queue in self.plans.items() if queue}


class LeadModel(ScriptedChatModel):
    """The lead agent: answers a message containing a trigger with that trigger's turn, once,
    and anything else with a short reply. A turn's tool results get "Done."."""

    on: SkipValidation[dict[str, ScriptedTurn]] = Field(default_factory=dict)

    @override
    def _next_result(self, messages: list[BaseMessage], kwargs: dict[str, Any]) -> ChatResult:
        last = messages[-1]
        reply: ScriptedTurn | str = "Done." if isinstance(last, ToolMessage) else "Noted."
        if isinstance(last, HumanMessage):
            for trigger in list(self.on):
                if trigger in str(last.content):
                    reply = self.on.pop(trigger)
                    break
        self.script = [reply]
        self._cursor = 0
        return super()._next_result(messages, kwargs)


def bound_tools(model: ScriptedChatModel) -> set[str]:
    return {name for c in model.calls for name in c.tool_names}


# ---------------------------------------------------------------------------------------------
# Sessions


@dataclass(frozen=True)
class Until:
    """What a session waits for before it quits, besides its steps."""

    finished: int = 0
    """How many leads must finish."""
    started: asyncio.Event | None = None
    """Set once a specialist starts that never finishes, so /quit has to cancel it."""


STEPS_DONE = Until()


async def session(
    project: Path,
    investigation: str,
    world: World | Surroundings,
    lines: str,
    *steps: tuple[str, str],
    until: Until = STEPS_DONE,
) -> str:
    """Open `investigation`, type `lines`, then answer each `(marker, reply)` step in turn.

    A marker counts once it appears in the transcript or on the panel as often as the steps
    so far have waited for it.
    """
    buf = io.StringIO()
    console = Console(file=buf, width=240, no_color=True, highlight=False)
    panel = PanelOutput(columns=240)
    done = 0

    async def on_finish(_session: object, _finished: object) -> None:
        nonlocal done
        done += 1

    async def wait_for(condition: Callable[[], bool]) -> None:
        while not condition():
            await asyncio.sleep(0.01)

    def shown(marker: str, times: int) -> Callable[[], bool]:
        return lambda: (buf.getvalue() + panel.painted).count(marker) >= times

    waited: dict[str, int] = {}
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            investigation,
            surroundings=world.surroundings() if isinstance(world, World) else world,
            host=SessionHost(driver=pipe.drive(panel, console), on_lead_finished=on_finish),
        )
    )
    try:
        async with asyncio.timeout(20):
            pipe.send_text(lines)
            for marker, reply in steps:
                waited[marker] = waited.get(marker, 0) + 1
                await wait_for(shown(marker, waited[marker]))
                pipe.send_text(reply)
            await wait_for(lambda: done >= until.finished)
            if until.started is not None:
                # This specialist stays in Thinking until /quit cancels it.
                await until.started.wait()
            else:
                await wait_for(
                    lambda: "Thinking" not in panel.current and "Reporting" not in panel.current
                )
    finally:
        pipe.send_text("/quit\ny\n")  # y cancels a job still running
        await asyncio.wait_for(task, 20)
    return buf.getvalue()


def tool_answers(model: ScriptedChatModel) -> list[ToolMessage]:
    """The tool answers in `model`'s last call, oldest first."""
    return [m for m in model.calls[-1].messages if isinstance(m, ToolMessage)]


async def leads(project: Path, investigation: str = "acme") -> list[Lead]:
    async with await Store.open(project) as store:
        return await store.list_leads(investigation)


def only(found: list[Lead], specialist: str, state: LeadState | None = None) -> Lead:
    [lead] = [
        lead
        for lead in found
        if lead.specialist == specialist and (state is None or lead.state is state)
    ]
    return lead


async def entity_id(project: Path, type_: EntityType, value: str) -> VanteId:
    async with await Store.open(project) as store:
        [entity] = await store.find_entities(type_, value)
    return entity.id


LEAD_AGENT_TOOLS = {
    "evidence_for",
    "find_entities",
    "get_lead",
    "neighbors",
    "open_leads",
    "propose_entity",
    "propose_lead",
    "propose_relation",
    "read_artifact",
}
"""Every tool the lead agent has: none approves a lead, runs an adapter or changes scope."""


def asked_with(model: ScriptedChatModel, text: str) -> RecordedCall:
    """The one call `model` got whose last message contains `text`."""
    [asked] = [c for c in model.calls if text in str(c.messages[-1].content)]
    return asked


def asserting(claim: Claim, wanted: str) -> bool:
    """Whether `claim` asserts an entity of value `wanted` or a relation of type `wanted`."""
    asserted = claim.asserts
    if isinstance(asserted, Relation):
        return asserted.type.value == wanted
    return asserted.value == wanted
