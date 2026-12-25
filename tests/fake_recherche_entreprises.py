"""The French company search: a recorded answer, answers built from it, and replayed runs.

`search-exemple.json` has the shape the API answered with in December 2026, but its companies
and officers are invented. The withheld values are those the source's own code writes.
"""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2

from vante.adapters.base import InputEntity, RunContext
from vante.adapters.registry import NATIVE_ADAPTERS
from vante.config import Config
from vante.schema import ContractRecord, EntityType, VanteId

NAME = "recherche-entreprises"
ANSWER = (Path(__file__).parent / "fixtures" / NAME / "search-exemple.json").read_text()

type Handler = Callable[[httpx2.Request], httpx2.Response]


def answer(body: object) -> Handler:
    return lambda request: httpx2.Response(200, text=json.dumps(body))


def match(**fields: object) -> dict[str, Any]:
    """The first match of `ANSWER` without officers, changed by `fields`."""
    return json.loads(ANSWER)["results"][0] | {"dirigeants": []} | fields


def person(**fields: object) -> dict[str, object]:
    officer: dict[str, object] = {
        "nom": "FICTIF",
        "prenoms": "PAUL",
        "date_de_naissance": "1960-12",
        "qualite": "Gérant",
        "type_dirigeant": "personne physique",
    }
    return officer | fields


async def replay(
    directory: Path,
    handler: Handler,
    *names: str,
    type: EntityType = EntityType.ORGANIZATION,
    **settings: int,
) -> list[ContractRecord]:
    native = NATIVE_ADAPTERS[NAME]
    inputs = [
        InputEntity(id=VanteId.parse(f"e{i}"), type=type, value=name)
        for i, name in enumerate(names or ("Exemple",), 1)
    ]
    config = Config.model_validate({"recherche_entreprises": settings})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
        context = RunContext(
            inputs=inputs, artifact_dir=directory, http=client, settings=native.settings(config)
        )
        return [record async for record in native.adapter.run(context)]


def entities(records: list[ContractRecord]) -> list[tuple[str, str, tuple[str, ...]]]:
    return [(r.type, r.value, r.identifiers) for r in records if r.kind == "entity"]


def officers(records: list[ContractRecord]) -> list[tuple[str, str, str, object]]:
    """Every relation as its type, the names of its ends, and its attributes."""
    names = {r.ref: r.value for r in records if r.kind == "entity"}
    return [
        (
            r.type,
            names[r.source.model_dump()["ref"]],
            names[r.target.model_dump()["ref"]],
            r.attributes,
        )
        for r in records
        if r.kind == "relation"
    ]


def outcomes(records: list[ContractRecord]) -> list[tuple[str, str]]:
    return [(str(r.subject), r.status) for r in records if r.kind == "outcome"]
