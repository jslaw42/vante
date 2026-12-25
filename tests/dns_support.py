"""Runs of the native DNS adapter on recorded DoH responses."""

import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx2
from fake_dns import RESOLVER, replay_fixtures

from vante.adapters.base import InputEntity, RunContext
from vante.adapters.dns import DnsAdapter
from vante.config import DnsSettings
from vante.schema import EntityType, VanteId, parse_record, serialize_record

type Handler = (
    Callable[[httpx2.Request], httpx2.Response]
    | Callable[[httpx2.Request], Coroutine[Any, Any, httpx2.Response]]
)


async def run_dns(
    tmp_path: Path,
    *domains: str,
    handler: Handler = replay_fixtures,
    resolver: str = RESOLVER,
) -> list[dict[str, object]]:
    """Run the adapter on input domains e1, e2, ... and return its records as parsed JSONL."""
    inputs = [
        InputEntity(id=VanteId.parse(f"e{n}"), type=EntityType.DOMAIN, value=domain)
        for n, domain in enumerate(domains, start=1)
    ]
    settings = DnsSettings.model_validate({"resolver": resolver})
    tmp_path.mkdir(exist_ok=True)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        context = RunContext(inputs=inputs, artifact_dir=tmp_path, http=http, settings=settings)
        lines = [serialize_record(record) async for record in DnsAdapter().run(context)]
    assert [serialize_record(parse_record(line)) for line in lines] == lines
    return [json.loads(line) for line in lines]


def relations(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return [record for record in records if record["kind"] == "relation"]


def entities(records: list[dict[str, object]]) -> list[dict[str, object]]:
    return [record for record in records if record["kind"] == "entity"]
