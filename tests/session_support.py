"""Set up a project, run a scripted session on it and read what the session showed or stored.

The tests that use it run with the `session_environment` fixture.
"""

import asyncio
import io
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from fake_containers import FakeContainerCli
from fake_registry import FOUND_WWW, fixture_registry
from fake_terminal import PanelOutput, Script, capture_console
from rich.console import Console

from vante.agents import Surroundings
from vante.blackboard import Blackboard
from vante.config import load_config
from vante.project import INVESTIGATIONS_DIR, init_project, new_investigation
from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.session import SessionHost, run_session
from vante.session._opening import SAVED_TRANSCRIPT_NAME
from vante.specialists import AdapterEnvironment, specialist_capabilities
from vante.store import AnalystInput, NewClaim, Relation, Store
from vante.store.store import DATABASE_NAME

HUGE = 10**30
"""An ID number too large for SQLite's integers."""


async def set_event(event: asyncio.Event) -> None:
    event.set()


def saved_transcript(project: Path, investigation: str = "acme") -> Path:
    return project / INVESTIGATIONS_DIR / investigation / SAVED_TRANSCRIPT_NAME


async def setup_project(
    tmp_path: Path,
    *,
    name: str = "acme",
    seeds: list[str] | None = None,
    purpose: str = "Map perimeter",
    containers: FakeContainerCli | None = None,
) -> Path:
    directory = await init_project(tmp_path / "case")
    reg = fixture_registry()
    cli = FakeContainerCli(stdout=FOUND_WWW) if containers is None else containers

    async def board() -> Blackboard:
        cfg = load_config(project_dir=directory)
        caps = await specialist_capabilities(AdapterEnvironment(cfg, reg, cli))
        return Blackboard.from_config(cfg, caps)

    await new_investigation(
        directory,
        name,
        seeds if seeds is not None else ["domain:example.com"],
        purpose=purpose,
        blackboard=board,
    )
    return directory


async def scripted_session(
    project: Path,
    lines: str,
    *steps: tuple[str, str],
    output: PanelOutput | None = None,
    capture: tuple[Console, io.StringIO] | None = None,
) -> str:
    console, buf = capture or capture_console()
    pipe = Script()
    task = asyncio.create_task(
        run_session(
            project,
            "acme",
            surroundings=Surroundings(registry=fixture_registry(), containers=FakeContainerCli()),
            host=SessionHost(driver=pipe.drive(output or PanelOutput(), console)),
        )
    )
    try:
        async with asyncio.timeout(5):
            pipe.send_text(lines)
            for marker, reply in steps:
                while marker not in buf.getvalue():
                    await asyncio.sleep(0.01)
                pipe.send_text(reply)
    finally:
        pipe.send_text("/quit\ny\n")
        await asyncio.wait_for(task, 5)
    return buf.getvalue()


async def review(project: Path, lines: str) -> str:
    """Run `lines` in a session wide enough that table cells don't wrap."""
    buf = io.StringIO()
    return await scripted_session(
        project, lines, capture=(Console(file=buf, width=240, no_color=True), buf)
    )


def sections(out: str, *markers: str) -> list[str]:
    """`out` cut at each marker in turn: the text before the first, then one part per marker."""
    parts: list[str] = []
    rest = out
    for marker in markers:
        before, found, rest = rest.partition(marker)
        assert found, f"no {marker!r} in:\n{out}"
        parts.append(before)
    return [*parts, rest]


def table_rows(out: str) -> list[list[str]]:
    """The cells of every table row in `out`, header included."""
    return [
        [cell.strip() for cell in line.replace("┃", "│").split("│")]
        for line in out.splitlines()
        if "│" in line or "┃" in line
    ]


def row(out: str, label: str) -> list[str]:
    """The cells of the table row whose first cell is `label`."""
    for cells in table_rows(out):
        if cells[0] == label:
            return cells
    raise AssertionError(f"no row {label!r} in:\n{out}")


def notices(out: str) -> list[str]:
    return [line.strip() for line in out.splitlines() if line.strip().startswith("Proposed c")]


def dump(project: Path) -> list[tuple[object, ...]]:
    """Every row of every table, to show that nothing was written."""
    conn = sqlite3.connect(project / DATABASE_NAME)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            )
        ]
        return [
            (table, *row)
            for table in tables
            for row in conn.execute(f"SELECT * FROM {table}")  # noqa: S608 - table names
        ]
    finally:
        conn.close()


JANE = Entity(type=EntityType.PERSON, value="Jane Doe")
ACME_CORP = Entity(type=EntityType.ORGANIZATION, value="Acme Corp")


@dataclass(frozen=True)
class Proposed:
    jane: VanteId
    acme_corp: VanteId
    employed_by: VanteId
    said: VanteId


async def proposed_claims(project: Path) -> Proposed:
    """c1 Jane Doe, c2 Acme Corp and c3 `c1 employed_by c2`, all proposed in `beta`."""
    await new_investigation(project, "beta", ["domain:example.org"], purpose="Other case")
    async with await Store.open(project) as store, store.write() as tx:
        said = await tx.record_evidence(AnalystInput("beta", "Jane Doe works at Acme Corp"))
        claims = [
            await tx.propose_claim(
                NewClaim(asserts, confidence=0.8, rationale="said", evidence=[said]),
                investigation="beta",
            )
            for asserts in (JANE, ACME_CORP)
        ]
        works = await tx.propose_claim(
            NewClaim(
                Relation(RelationType.EMPLOYED_BY, claims[0].id, claims[1].id),
                confidence=0.7,
                rationale="works at",
                evidence=[said],
            ),
            investigation="beta",
        )
    return Proposed(claims[0].id, claims[1].id, works.id, said)
