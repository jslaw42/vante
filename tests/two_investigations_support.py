"""A project with two investigations, sessions in either, and scripted proposals."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from end_to_end_support import STEPS_DONE, Until
from end_to_end_support import session as scripted_session
from fake_containers import FakeContainerCli
from fake_dns import dns_transport
from fake_llm import ScriptedCall, ScriptedChatModel
from fake_registry import FOUND_WWW, fixture_registry
from langchain_core.messages import ToolMessage
from session_support import setup_project

from vante.adapters.registry import Registry
from vante.agents import Surroundings
from vante.blackboard import Blackboard
from vante.config import load_config
from vante.project import new_investigation
from vante.schema import VanteId
from vante.specialists import AdapterEnvironment, specialist_capabilities


@dataclass
class Session:
    """What one session printed, and the fakes it ran against."""

    out: str
    containers: FakeContainerCli


@dataclass
class Fakes:
    registry: Registry | None = None
    containers: FakeContainerCli = field(default_factory=lambda: FakeContainerCli(stdout=FOUND_WWW))


async def session(
    project: Path,
    investigation: str,
    lines: str,
    *steps: tuple[str, str],
    fakes: Fakes | None = None,
    until: Until = STEPS_DONE,
) -> Session:
    """A session of `end_to_end_support` with the fixture adapters and specialists."""
    fakes = fakes or Fakes()
    world = Surroundings(
        registry=fakes.registry or fixture_registry(),
        containers=fakes.containers,
        transport=dns_transport(),
    )
    out = await scripted_session(project, investigation, world, lines, *steps, until=until)
    return Session(out, fakes.containers)


def proposal(name: str, *, cites_message: bool = True, **args: Any) -> ScriptedCall:
    return ScriptedCall(
        name,
        {"confidence": 0.8, "rationale": "the analyst said so", "cites_message": cites_message}
        | args,
    )


def person(value: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_entity", type="person", value=value, **extra)


def organization(value: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_entity", type="organization", value=value, **extra)


def relation(source: str, type_: str, target: str, **extra: Any) -> ScriptedCall:
    return proposal("propose_relation", source=source, type=type_, target=target, **extra)


def proposal_answers(model: ScriptedChatModel) -> list[dict[str, Any]]:
    """Every proposal tool result the model has been shown, in order, without repeats."""
    seen: dict[str, dict[str, Any]] = {}
    for call in model.calls:
        for message in call.messages:
            if isinstance(message, ToolMessage) and message.tool_call_id not in seen:
                seen[message.tool_call_id] = json.loads(str(message.content))
    return list(seen.values())


def claim_id(number: int) -> VanteId:
    return VanteId.parse(f"c{number}")


async def blackboard(project: Path) -> Blackboard:
    config = load_config(project_dir=project)
    caps = await specialist_capabilities(
        AdapterEnvironment(config, fixture_registry(), FakeContainerCli())
    )
    return Blackboard.from_config(config, caps)


async def two_investigations(tmp_path: Path) -> Path:
    project = await setup_project(tmp_path)
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    return project
