"""The commands that list, inspect and decide claims."""

import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from vante.claim_review import (
    UNKNOWN_ORIGIN,
    assertion,
    blocked_reason,
    decision,
    endpoint_label,
    endpoint_state,
    endpoints,
    fact_label,
    merge_outcome,
    merge_preview_lines,
    merge_question,
    origin,
    rejected_endpoints,
)
from vante.claims import (
    ClaimRefusal,
    ClaimRefusedError,
    confirm_claim,
    preview_confirmation,
    reject_claims,
)
from vante.schema import IdKind, InvalidVanteIdError, VanteId, is_id_argument, parse_id
from vante.session._command_helpers import (
    format_evidence_summary,
    load_entities,
    parse_id_arguments,
)
from vante.session._rendering import redact
from vante.store import Claim, ClaimStatus, MergePreview, StoreError

if TYPE_CHECKING:
    from vante.session._session import Session

CLAIM_FILTERS = {
    word: f"Show {word} claims"
    for word in ("all", ClaimStatus.CONFIRMED.value, ClaimStatus.REJECTED.value)
}


async def claims_command(session: "Session", args: list[str]) -> bool:
    raw = args[0].lower() if args else ClaimStatus.PROPOSED.value
    lead = None
    if is_id_argument(raw):
        try:
            parsed = parse_id(raw, IdKind.CLAIM, IdKind.LEAD)
        except InvalidVanteIdError as error:
            session.echo(str(error), style="red")
            return True
        if parsed.kind is IdKind.CLAIM:
            return await _show_claim(session, parsed)
        lead = parsed
        raw = "all"
    if raw != "all" and raw not in ClaimStatus:
        session.echo(
            f"Unknown claim filter {args[0]!r}; use all, confirmed, rejected or a claim ID "
            "such as c7, or a lead ID such as l12",
            style="red",
        )
        return True
    status = None if raw == "all" else ClaimStatus(raw)
    # Load every piece of store data before printing so background output can't interleave.
    every_claim = await _claims(session)
    shown = [claim for claim in every_claim.values() if status in (None, claim.status)]
    if lead is not None:
        shown = [claim for claim in shown if claim.originating_lead == lead]
        if not shown:
            session.echo(f"No claims from lead {lead}.")
            return True
    if not shown:
        label = "" if status is None else f"{status.value} "
        session.echo(f"No {label}claims in this project.")
        return True
    entities = await load_entities(
        session.store,
        (
            endpoint
            for claim in shown
            for endpoint in endpoints(claim)
            if endpoint.kind is IdKind.ENTITY
        ),
    )

    table = Table(show_edge=False)
    for col in ("ID", "Status", "Origin", "Confidence", "Assertion", "Note"):
        table.add_column(col, no_wrap=col in ("ID", "Status", "Confidence"))
    for claim in shown:
        rejected = rejected_endpoints(claim, every_claim)
        table.add_row(
            Text(str(claim.id)),
            Text(claim.status.value),
            Text(redact(origin(claim))),
            Text(f"{claim.confidence:.2f}"),
            Text(redact(assertion(claim, every_claim, entities))),
            Text(blocked_reason(rejected) if rejected else "", style="yellow"),
        )
    session.print(table)
    return True


async def _show_claim(session: "Session", claim_id: VanteId) -> bool:
    # Load every piece of store data before printing so background output can't interleave.
    every_claim = await _claims(session)
    claim = every_claim.get(claim_id)
    if claim is None:
        session.echo(f"No claim {claim_id}. Use /claims all to list claims.", style="red")
        return True
    audit = await session.store.claim_decision(claim.id)
    evidence_list = [await session.store.get_evidence(ev) for ev in claim.evidence]
    entities = await load_entities(
        session.store, (endpoint for endpoint in endpoints(claim) if endpoint.kind is IdKind.ENTITY)
    )

    kind = "relation" if endpoints(claim) else "entity"
    summary = assertion(claim, every_claim, entities)
    session.echo(f"{claim.id} ({kind}, {claim.status.value}): {summary}", style="bold")
    claim_origin = origin(claim)
    if claim.originating_investigation is None:
        claim_origin = f"{UNKNOWN_ORIGIN} (proposed before vante recorded origins)"
    if claim.originating_lead is not None:
        claim_origin += f" · lead {claim.originating_lead}"
    session.echo(f"Origin: {claim_origin}")
    session.echo(f"Confidence: {claim.confidence:.2f}")
    session.echo(f"Rationale: {claim.rationale}")

    ev_table = Table(title="Evidence", show_edge=False)
    for col in ("ID", "Investigation", "Kind", "Source"):
        ev_table.add_column(col, no_wrap=col in ("ID", "Kind"))
    for ev in evidence_list:
        ev_table.add_row(
            Text(str(ev.id)),
            Text(redact(ev.record.investigation)),
            Text(ev.kind.value),
            Text(redact(format_evidence_summary(ev))),
        )
    session.print(ev_table)

    if endpoints(claim):
        ends = Table(title="Endpoints", show_edge=False)
        for col in ("End", "Refers to", "State"):
            ends.add_column(col)
        for end, endpoint in zip(("source", "target"), endpoints(claim), strict=True):
            ends.add_row(
                Text(end),
                Text(redact(endpoint_label(endpoint, every_claim, entities))),
                Text(endpoint_state(endpoint, every_claim, entities)),
            )
        session.print(ends)
        rejected = rejected_endpoints(claim, every_claim)
        if rejected:
            session.echo(blocked_reason(rejected).capitalize() + ".", style="yellow")
    session.echo(f"Decision: {decision(claim, audit)}")
    return True


async def confirm_command(session: "Session", args: list[str]) -> bool:
    try:
        parsed = parse_id(args[0], IdKind.CLAIM)
    except InvalidVanteIdError as error:
        session.echo(str(error), style="red")
        return True
    merge: MergePreview | None = None
    try:
        claim, merge = await preview_confirmation(session.store, parsed)
        if merge is not None and not await _approves_merge(session, claim, merge):
            return True
        confirmed = await confirm_claim(
            session.store, parsed, investigation=session.investigation, merge=merge
        )
    except ClaimRefusedError as error:
        _show_claim_refusal(session, error.refusal)
        return True
    except StoreError as error:
        again = f"; run /confirm {parsed} to review it again" if merge else ""
        session.echo(f"{parsed}: {error}{again}", style="red")
        return True
    if merge is not None:
        outcome = merge_outcome(merge)
        label = str(confirmed.id)
    else:
        outcome = fact_label(confirmed)
        label = f"{confirmed.id} ({await _assertion(session, confirmed, await _claims(session))})"
    session.echo(
        f"Confirmed {label} in {session.investigation}: {outcome}. "
        "Confirming adds no seed and starts no work.",
        style="green",
    )
    return True


async def _approves_merge(session: "Session", claim: Claim, preview: MergePreview) -> bool:
    """Show the merge a same_as claim makes and ask for a second, explicit yes."""
    for line in merge_preview_lines(claim, preview):
        session.echo(redact(line), style="yellow")
    approved = await session.questions.ask(
        redact(merge_question(claim, preview)), default=False, drop_typeahead=True
    )
    if not approved:
        session.echo(f"Merge cancelled; {claim.id} stays proposed and nothing changed.")
    return approved


async def reject_command(session: "Session", args: list[str]) -> bool:
    tokens = []
    reason = None
    for match in re.finditer(r"\S+", args[0]):
        word = match.group()
        if tokens and word == "--":
            reason = args[0][match.end() :].lstrip() or None
            break
        if tokens and not is_id_argument(word):
            reason = args[0][match.start() :]
            break
        tokens.append(word)
    ids = parse_id_arguments(session, tokens, IdKind.CLAIM)
    if ids is None:
        return True
    try:
        result = await reject_claims(
            session.store, ids, investigation=session.investigation, reason=reason
        )
    except StoreError as error:
        session.echo(f"Could not reject claims: {error}", style="red")
        return True
    for refusal in result.refused:
        _show_claim_refusal(session, refusal)
    if result.rejected:
        await _show_rejections(session, result.rejected)
    return True


async def _show_rejections(session: "Session", claims: Sequence[Claim]) -> None:
    """Show the rejected claims and the relation claims they now block."""
    every_claim = await _claims(session)
    for claim in claims:
        summary = await _assertion(session, claim, every_claim)
        session.echo(f"Rejected {claim.id} ({summary}).")
    rejected = {claim.id for claim in claims}
    for dependent in every_claim.values():
        blocked = rejected_endpoints(dependent, every_claim)
        if rejected.intersection(blocked):
            session.echo(f"{dependent.id} is now {blocked_reason(blocked)}.", style="yellow")


def _show_claim_refusal(session: "Session", refusal: ClaimRefusal) -> None:
    hint = " Use /claims to list proposed claims." if refusal.unknown else ""
    session.echo(f"{refusal.reason}{hint}", style="red")


async def _claims(session: "Session") -> dict[VanteId, Claim]:
    return {claim.id: claim for claim in await session.store.claims()}


async def _assertion(session: "Session", claim: Claim, every_claim: Mapping[VanteId, Claim]) -> str:
    entities = await load_entities(
        session.store, (endpoint for endpoint in endpoints(claim) if endpoint.kind is IdKind.ENTITY)
    )
    return assertion(claim, every_claim, entities)
