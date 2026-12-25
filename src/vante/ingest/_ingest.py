"""One ingest from the first record to the commit."""

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    Iterable,
)
from contextlib import aclosing
from pathlib import Path

from vante.ingest._artifacts import check_artifacts, store_artifacts
from vante.ingest._records import RunRecords
from vante.ingest._relations import check_relations
from vante.ingest._run import AdapterRunMetadata, AdapterRunSummary, AfterIngest, IngestError
from vante.ingest._writing import run_evidence, write_records
from vante.schema import (
    ContractRecord,
)
from vante.store import (
    Store,
)


async def ingest(
    store: Store,
    run: AdapterRunMetadata,
    records: AsyncIterable[ContractRecord] | Iterable[ContractRecord],
    *,
    artifact_dir: Path,
    after: AfterIngest | None = None,
) -> AdapterRunSummary:
    """Check one adapter run's records, then store them with the run's evidence in one go.

    `records` is what the adapter returned, header first, and `artifact_dir`
    is the directory it wrote its artifacts to. Raises `IngestError`, having
    written nothing, if the record stream fails or any record breaks a rule.
    Stored artifact files are content-addressed and may outlive a transaction
    that fails after them, but nothing in the database refers to them then.
    `after`, if given, runs in the same transaction once the run is stored, so
    its writes commit or roll back with the run's. Ingest itself proposes no leads.
    """
    try:
        run_records = RunRecords(run, store.redactor)
        async with aclosing(_numbered(records)) as numbered:
            async for line, record in numbered:
                run_records.add(line, record)
        if run_records.header is None:
            raise IngestError(1, "no records; the output must start with a header record")
        await check_relations(store, run_records)
        files = await asyncio.to_thread(check_artifacts, run_records.artifacts, artifact_dir)
        artifacts = await store_artifacts(store, run_records, files)
        evidence = run_evidence(run_records, run_records.header, artifacts)
        return await write_records(store, run_records, evidence, after)
    except IngestError as error:
        redacted = store.redactor.redact_text(error.message)
        if redacted != error.message:
            raise IngestError(error.line, redacted) from None
        raise


async def _numbered(
    records: AsyncIterable[ContractRecord] | Iterable[ContractRecord],
) -> AsyncGenerator[tuple[int, ContractRecord]]:
    """Each record with its line number. A stream that fails raises `IngestError`.

    An async generator that ingest stops reading early, because a record broke
    a rule, is closed so the adapter run stops too.
    """
    line = 0
    stream: AsyncIterable[ContractRecord] = (
        records if isinstance(records, AsyncIterable) else _async(records)
    )
    try:
        async for record in stream:
            line += 1
            yield line, record
    except Exception as error:  # chained, not logged: vante's own runs pass finished records
        raise IngestError(line + 1, f"the adapter run failed: {error}") from error
    finally:
        if isinstance(stream, AsyncGenerator):
            await stream.aclose()


async def _async(records: Iterable[ContractRecord]) -> AsyncGenerator[ContractRecord]:
    for record in records:
        yield record
