"""`/confirm` on a same_as claim: preview the merge, then ask again before writing (ADR-0017)."""

import asyncio
import io
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import override

from fake_containers import FakeContainerCli
from fake_terminal import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from test_session import environment, fixture_registry, setup_project
from test_session_claims import review

from vante.schema import Entity, EntityType, RelationType, VanteId
from vante.session import run_session
from vante.store import AnalystInput, ClaimStatus, Relation, Store
from vante.store.store import DATABASE_NAME

__all__ = ["environment"]

QUESTION = "[y/N]"


@dataclass(frozen=True)
class Merge:
    jane: VanteId
    j_doe: VanteId
    acme: VanteId
    same: VanteId
    page: VanteId


async def merge_claim(project: Path) -> Merge:
    """e-Jane Doe (older) and e-J. Doe, J. Doe employed_by Acme Corp, and a same_as claim."""
    async with await Store.open(project) as store, store.write() as tx:
        said = await tx.record_evidence(AnalystInput("acme", "J. Doe works at Acme Corp"))
        jane = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="Jane Doe"), evidence=said
        )
        j_doe = await tx.upsert_entity(
            Entity(type=EntityType.PERSON, value="J. Doe"), evidence=said
        )
        acme = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme Corp"), evidence=said
        )
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, j_doe.id, acme.id), evidence=said
        )
        page = await tx.record_evidence(AnalystInput("acme", "both names on one page"))
        same = await tx.propose_claim(
            Relation(RelationType.SAME_AS, j_doe.id, jane.id),
            investigation="acme",
            confidence=0.6,
            rationale="same photo",
            evidence=[page],
        )
    return Merge(jane.id, j_doe.id, acme.id, same.id, page)


def dump(project: Path) -> list[tuple[object, ...]]:
    """Every row of every table, to show a cancelled merge wrote nothing."""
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


class Answer(DummyOutput):
    """Answer the first yes/no question once it is on screen, after `before` runs."""

    def __init__(self, send: Callable[[str], None], answer: str, before: Callable[[], None]):
        self.send = send
        self.answer = answer
        self.before = before
        self.text = ""
        self.answered = False

    @override
    def write(self, data: str) -> None:
        if self.answered:
            return
        self.text += data
        if QUESTION in self.text:
            self.answered = True
            self.before()
            asyncio.get_running_loop().call_soon(self.send, self.answer)


async def answered(
    project: Path,
    command: str,
    answer: str,
    *,
    done: str,
    then: str = "",
    before: Callable[[], None] = lambda: None,
) -> tuple[str, Answer]:
    """Run `command`, give `answer` to its question, wait for `done`, then run `then`."""
    buf = io.StringIO()
    console = Console(file=buf, width=240, no_color=True)
    with create_pipe_input() as pipe:
        output = Answer(pipe.send_text, answer, before)
        task = asyncio.create_task(
            run_session(
                project,
                "acme",
                registry=fixture_registry(),
                containers=FakeContainerCli(),
                prompt_input=pipe,
                prompt_output=output,
                console=console,
            )
        )
        try:
            async with asyncio.timeout(5):
                pipe.send_text(command)
                while done not in buf.getvalue():
                    await asyncio.sleep(0.01)
                pipe.send_text(then)
                if then:
                    await asyncio.sleep(0.2)
        finally:
            pipe.send_text("/quit\ny\n")
            await asyncio.wait_for(task, 5)
    return buf.getvalue(), output


async def test_the_preview_shows_both_entities_the_survivor_redirect_evidence_and_relations(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    before = dump(project)

    out, output = await answered(project, f"/confirm {merge.same}\n", "n\n", done="cancelled")

    assert f"{merge.same} asserts {merge.j_doe} same_as {merge.jane}" in out
    assert f"Keeps {merge.jane} (person: Jane Doe), the oldest ID" in out
    assert (
        f"Merges {merge.j_doe} (person: J. Doe); {merge.j_doe} will redirect to {merge.jane}" in out
    )
    assert f"Evidence {merge.jane} gains: " in out
    assert str(merge.page) in out.split("Evidence")[1].splitlines()[0]
    assert (
        f"Relation {merge.j_doe} employed_by {merge.acme} becomes "
        f"{merge.jane} employed_by {merge.acme}" in out
    )
    assert f"Merge {merge.j_doe} into {merge.jane} and confirm {merge.same}? [y/N]" in output.text
    assert f"Merge cancelled; {merge.same} stays proposed and nothing changed." in out
    assert dump(project) == before


async def test_end_of_input_at_the_question_cancels_the_merge(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    before = dump(project)

    out, _ = await answered(project, f"/confirm {merge.same}\n", "\x04", done="cancelled")

    assert f"Merge cancelled; {merge.same} stays proposed and nothing changed." in out
    assert dump(project) == before


async def test_a_confirmed_merge_resolves_the_old_id_after_reopening(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.add_seed("acme", merge.jane)

    out, _ = await answered(project, f"/confirm {merge.same}\n", "y\n", done="starts no work")
    reopened = await review(project, f"/seed {merge.j_doe}\n/claims {merge.same}\n")

    assert (
        f"Confirmed {merge.same} in acme: merged {merge.j_doe} into {merge.jane}; "
        f"{merge.j_doe} now redirects to {merge.jane}." in out
    )
    assert f"{merge.jane} (person: Jane Doe) is already a seed of acme; nothing added." in reopened
    assert f"fact {merge.jane}" in reopened
    async with await Store.open(project) as store:
        assert (await store.get_claim(merge.same)).status is ClaimStatus.CONFIRMED
        assert (await store.get_entity(merge.j_doe)).id == merge.jane
        [relation] = await store.relations_of(merge.j_doe)
        assert relation.source == merge.jane
        survivor = await store.get_entity(merge.jane)
        assert merge.page in survivor.evidence
        audit = [e for e in await store.audit_log() if e.subject == merge.same]
    assert [(e.investigation, e.action) for e in audit] == [("acme", "claim_confirmed")]


async def test_a_merge_that_changed_while_asking_is_refused_without_writing(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    meanwhile: list[list[tuple[object, ...]]] = []

    def background_finding() -> None:
        """A lead links more evidence to J. Doe while the analyst reads the preview."""
        conn = sqlite3.connect(project / DATABASE_NAME)
        with conn:
            conn.execute(
                "INSERT INTO entity_evidence (entity_id, evidence_id) VALUES (?, ?)",
                (merge.j_doe.number, merge.page.number),
            )
        conn.close()
        meanwhile.append(dump(project))

    out, _ = await answered(
        project, f"/confirm {merge.same}\n", "y\n", done="again", before=background_finding
    )

    assert f"{merge.same}: the merge {merge.same} asserts changed since it was previewed" in out
    assert dump(project) == meanwhile[0]
    async with await Store.open(project) as store:
        assert (await store.get_claim(merge.same)).status is ClaimStatus.PROPOSED
        assert (await store.get_entity(merge.j_doe)).id == merge.j_doe


async def test_a_same_as_with_an_unconfirmed_endpoint_is_refused_before_asking(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    async with await Store.open(project) as store, store.write() as tx:
        alias = await tx.propose_claim(
            Entity(type=EntityType.PERSON, value="Jane D."),
            investigation="acme",
            confidence=0.5,
            rationale="alias",
            evidence=[merge.page],
        )
        pending = await tx.propose_claim(
            Relation(RelationType.SAME_AS, merge.jane, alias.id),
            investigation="acme",
            confidence=0.5,
            rationale="same",
            evidence=[merge.page],
        )
    before = dump(project)

    out = await review(project, f"/confirm {pending.id}\n")

    assert f"{pending.id}: the relation's endpoint {alias.id} is a proposed claim" in out
    assert QUESTION not in out
    assert dump(project) == before


async def test_preview_explains_combined_relations_and_confirmation_evidence(
    tmp_path: Path,
) -> None:
    project = await setup_project(tmp_path)
    merge = await merge_claim(project)
    async with await Store.open(project) as store, store.write() as tx:
        await tx.upsert_relation(
            Relation(RelationType.EMPLOYED_BY, merge.jane, merge.acme), evidence=merge.page
        )

    out, _ = await answered(project, f"/confirm {merge.same}\n", "n\n", done="cancelled")

    assert f"combines evidence with existing {merge.jane} employed_by {merge.acme}" in out
    assert "your confirmation" in out


async def test_preview_flags_self_loops_and_attribute_conflicts(tmp_path: Path) -> None:
    project = await setup_project(tmp_path)
    async with await Store.open(project) as store, store.write() as tx:
        said = await tx.record_evidence(AnalystInput("acme", "Two company names"))
        first = await tx.upsert_entity(
            Entity(type=EntityType.ORGANIZATION, value="Acme", attributes={"city": "Berlin"}),
            evidence=said,
        )
        other = await tx.upsert_entity(
            Entity(
                type=EntityType.ORGANIZATION,
                value="Acme Inc",
                attributes={"city": "London", "year": 2001},
            ),
            evidence=said,
        )
        await tx.upsert_relation(Relation(RelationType.OWNS, first.id, other.id), evidence=said)
        claim = await tx.propose_claim(
            Relation(RelationType.SAME_AS, first.id, other.id),
            investigation="acme",
            confidence=0.5,
            rationale="similar names",
            evidence=[said],
        )
    out, _ = await answered(project, f"/confirm {claim.id}\n", "n\n", done="cancelled")
    assert f"becomes {first.id} owns {first.id} (self-loop)" in out
    assert "Copies attributes: year" in out
    assert "Keeps existing values for: city" in out
