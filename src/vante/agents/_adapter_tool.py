"""`run_adapter`: how a specialist runs adapters on its lead's subjects (ADR-0022).

What it refuses, skips or cuts off is described in `vante.agents.specialist`.
"""

from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import BaseModel, ConfigDict, Field

from vante.adapters.base import AdapterManifest, AdapterRunError, RunnerError
from vante.adapters.registry import Registry
from vante.agent_tools import MAX_CITED_IDS
from vante.agents._assignment import Assignment
from vante.agents.langchain_tools import tool_error, tool_payload
from vante.ingest import IngestError
from vante.redaction import redacting_errors
from vante.runner import AdapterRunResult
from vante.schema import (
    IdKind,
    InvalidVanteIdError,
    SubjectOutcomeRecord,
    SubjectStatus,
    VanteId,
    parse_id,
)
from vante.specialists import AdapterCapability
from vante.store import AdapterRun, Lead, Store, StoredEntity, StoreError, UnknownIdError

type RunAdapter = Callable[[str, Sequence[VanteId]], Awaitable[AdapterRunResult]]
"""Runs the named adapter on the entities, for the specialist's lead."""


class _RunAdapterArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Adapter name on your effective allowlist for starting.")
    entity_ids: list[str] = Field(
        description=(
            "List of subject entity IDs from this lead (e.g. ['e1']). "
            "Only this lead's subjects may be passed; newly discovered entities are refused."
        )
    )


class AdapterTool:
    """`run_adapter` for one assignment. It remembers the adapters a rate limit cut off."""

    def __init__(
        self,
        assignment: Assignment,
        store: Store,
        registry: Registry,
        run_adapter: RunAdapter,
        cut_off: dict[str, str],
    ) -> None:
        self._store = store
        self._registry = registry
        self._run_adapter = run_adapter
        self._cut_off = cut_off
        self._scope = assignment.scope
        self._starting = {a.name for a in assignment.capabilities.starting_allowlist}
        self._declared = {a.name: a for a in assignment.capabilities.adapters}
        self._subjects: dict[VanteId, StoredEntity] = {e.id: e for e in assignment.subjects}

    def tool(self) -> BaseTool:
        """The tool the specialist's model calls."""
        return StructuredTool.from_function(
            coroutine=self._answer,
            name="run_adapter",
            description=(
                "Run an allowlisted adapter on one or more of this lead's subject entity IDs. "
                "Stores the run's output through ingest, links the evidence to this lead, and "
                "returns a compact summary (counts and new entity IDs, never raw output). "
                "Subjects of an unsupported entity type, or that the investigation scope leaves "
                "the adapter off for, are skipped and named, as are subjects the adapter reported "
                "failed or rate limited. An adapter that reports a rate limit can't be called "
                "again in this lead. incomplete_subjects have more matches than the adapter keeps, "
                "and source_totals gives the source's number of matches for each "
                "subject it has more of than the adapter read: say in your report that the list is "
                "incomplete."
            ),
            args_schema=_RunAdapterArgs,
            handle_tool_error=True,
            handle_validation_error=True,
        )

    async def _answer(self, name: str, entity_ids: list[str]) -> str:
        if name not in self._starting:
            raise tool_error(_adapter_refusal(name, self._declared, sorted(self._starting)))
        if name in self._cut_off:
            raise tool_error(self._cut_off[name])
        if not entity_ids:
            raise ToolException("entity_ids must contain at least one subject entity ID")

        requested = await self._requested_subjects(entity_ids)
        manifest = self._registry.get(name).manifest
        if manifest is None:
            raise ToolException(f"adapter {name!r} has no runnable manifest")

        eligible, skipped = self._split_eligible(name, manifest, requested)
        payload = await self._run(name, eligible, batch=manifest.batch)
        if skipped:
            payload["skipped"] = skipped
        return tool_payload(payload)

    async def _requested_subjects(self, entity_ids: Sequence[str]) -> list[StoredEntity]:
        """The lead's subjects `entity_ids` name, each once; refuses any other entity."""
        requested: list[StoredEntity] = []
        seen: set[VanteId] = set()
        refused: list[str] = []

        for raw in entity_ids:
            try:
                parsed = parse_id(raw, IdKind.ENTITY)
            except InvalidVanteIdError:
                refused.append(raw)
                continue
            try:
                entity = await self._store.get_entity(parsed)
            except UnknownIdError:
                refused.append(raw)
                continue
            if entity.id not in self._subjects:
                refused.append(raw)
                continue
            if entity.id not in seen:
                seen.add(entity.id)
                requested.append(self._subjects[entity.id])

        if refused:
            allowed_list = ", ".join(str(eid) for eid in self._subjects)
            bad_list = ", ".join(refused)
            raise ToolException(
                f"entity ID(s) outside this lead's subjects: {bad_list}. "
                f"Only this lead's subjects ({allowed_list}) may be passed to run_adapter; "
                "leave newly discovered entities to other leads."
            )
        return requested

    def _split_eligible(
        self, name: str, manifest: AdapterManifest, requested: Sequence[StoredEntity]
    ) -> tuple[list[StoredEntity], list[dict[str, str]]]:
        """The subjects the adapter may run on, and those it skips with the reason."""
        accepts_label = ", ".join(sorted(t.value for t in manifest.accepts))
        eligible: list[StoredEntity] = []
        skipped: list[dict[str, str]] = []
        for entity in requested:
            if entity.type not in manifest.accepts:
                reason = f"{name} accepts {accepts_label}, not {entity.type.value}"
            elif (pair := self._scope.left_off_pair(name, entity.id)) is not None:
                reason = f"active scope isn't permitted in this investigation: {pair.describe()}"
            else:
                eligible.append(entity)
                continue
            skipped.append({"id": str(entity.id), "type": entity.type.value, "reason": reason})
        return eligible, skipped

    async def _run(
        self, name: str, eligible: Sequence[StoredEntity], *, batch: bool
    ) -> dict[str, Any]:
        """Run the adapter, once for a batch or once per subject, until it is rate limited."""
        batches = [eligible] if batch and eligible else [[entity] for entity in eligible]
        results: list[AdapterRunResult] = []
        attempted = 0
        try:
            with redacting_errors():
                for subjects in batches:
                    attempted += len(subjects)
                    result = await self._run_adapter(name, [e.id for e in subjects])
                    results.append(result)
                    limited = _reported(result.summary.outcomes, "rate_limited")
                    if limited:
                        self._cut_off[name] = _cut_off_reason(
                            name, limited, result.summary.evidence
                        )
                        break
        except (RunnerError, AdapterRunError, IngestError, StoreError) as error:
            failure = tool_error(str(error))
            if not results:
                raise failure from None
            return _interrupted_summary(name, eligible, results, str(failure))

        payload = _run_summary(name, eligible[:attempted], results)
        if name in self._cut_off:
            payload["rate_limited"] = self._cut_off[name]
            if attempted < len(eligible):
                payload["not_run"] = [str(e.id) for e in eligible[attempted:]]
        return payload


def _interrupted_summary(
    name: str,
    eligible: Sequence[StoredEntity],
    results: Sequence[AdapterRunResult],
    error: str,
) -> dict[str, Any]:
    """What ran before `error`. Only a non-batch adapter can fail after a completed run."""
    completed = len(results)
    return {
        "adapter": name,
        "runs": [
            _run_summary(name, [subject], [result])
            for subject, result in zip(eligible[:completed], results, strict=True)
        ],
        "failed": {"id": str(eligible[completed].id), "error": error},
        "not_run": [str(e.id) for e in eligible[completed + 1 :]],
    }


def _adapter_refusal(
    name: str,
    declared_by_name: dict[str, AdapterCapability],
    allowed: list[str],
) -> str:
    cap = declared_by_name.get(name)
    if cap is not None:
        if cap.pullable:
            return (
                f"adapter {name!r} is not on the effective allowlist for starting because its "
                f"image is not pulled yet; run `vante tools pull {name}`"
            )
        reason = cap.reason or "unavailable"
        return f"adapter {name!r} is not available for starting: {reason}"
    allowed_str = ", ".join(allowed) if allowed else "none"
    return (
        f"adapter {name!r} is outside the effective allowlist for starting; "
        f"allowed adapters: {allowed_str}"
    )


def _run_summary(
    adapter_name: str,
    eligible: Sequence[StoredEntity],
    results: Sequence[AdapterRunResult],
) -> dict[str, Any]:
    new_ids: list[VanteId] = []
    seen_new: set[VanteId] = set()
    merged_ids: set[VanteId] = set()
    evidence_ids: list[str] = []
    claims_count = 0

    for result in results:
        evidence_ids.append(str(result.summary.evidence))
        claims_count += len(result.summary.claims)
        for eid in result.summary.new_entities:
            if eid not in seen_new:
                seen_new.add(eid)
                new_ids.append(eid)
        merged_ids.update(result.summary.merged_entities)

    payload: dict[str, Any] = {
        "adapter": adapter_name,
        "ran": bool(results),
        "inputs": [str(e.id) for e in eligible],
        "evidence_ids": evidence_ids,
        "new_entities_count": len(new_ids),
        "new_entity_ids": [str(eid) for eid in new_ids[:MAX_CITED_IDS]],
        "merged_entities_count": len(merged_ids),
        "claims_count": claims_count,
    }
    outcomes = [o for result in results for o in result.summary.outcomes]
    statuses: tuple[SubjectStatus, ...] = ("failed", "rate_limited", "incomplete")
    for status in statuses:
        reported = _reported(outcomes, status)
        if reported:
            payload[f"{status}_subjects"] = [str(subject) for subject in reported]
    totals = {str(o.subject): o.total for o in outcomes if o.total is not None}
    if totals:
        payload["source_totals"] = totals
    if len(new_ids) > MAX_CITED_IDS:
        payload["new_entities_truncated"] = len(new_ids) - MAX_CITED_IDS
    return payload


async def rate_limited_adapters(store: Store, lead: Lead) -> dict[str, str]:
    """The adapters the lead's runs so far cut off, each with the reason the model is given."""
    cut_off: dict[str, str] = {}
    for evidence in lead.runs:
        run = (await store.get_evidence(evidence)).record
        if isinstance(run, AdapterRun) and run.adapter not in cut_off:
            limited = _reported(run.outcomes, "rate_limited")
            if limited:
                cut_off[run.adapter] = _cut_off_reason(run.adapter, limited, evidence)
    return cut_off


def _reported(outcomes: Iterable[SubjectOutcomeRecord], status: SubjectStatus) -> list[VanteId]:
    """The subjects `outcomes` report with `status`, in order."""
    return [o.subject for o in outcomes if o.status == status]


def _cut_off_reason(adapter: str, limited: Sequence[VanteId], evidence: VanteId) -> str:
    subjects = ", ".join(str(subject) for subject in limited)
    return (
        f"{adapter} is rate limited for the rest of this lead: it reported {subjects} rate "
        f"limited in {evidence}, after backing off and retrying. Don't call it again in this "
        "lead; name the subjects it didn't cover in your report so a later lead can retry them."
    )
