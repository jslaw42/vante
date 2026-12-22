"""What the session tells the analyst about its models and where their requests go."""

from typing import TYPE_CHECKING

from vante.agents import investigation_thread_id
from vante.approvals import ApprovalError, Clearance
from vante.config import ModelRole, parse_model_reference
from vante.providers import ModelInUse, model_route, remote_when_mixed
from vante.session._rendering import redact
from vante.store import UsageRecord

if TYPE_CHECKING:
    from vante.session._session import Session


def model_lines(session: "Session") -> list[str]:
    """One redacted line per model: who calls it, how its requests travel, and whether its
    provider still needs approval."""
    lines: list[str] = []
    for model in session.models:
        route = model_route(model, session.config)
        line = f"{model.reference} for {', '.join(model.users)} · {route}"
        clearance = _clearance(session, model)
        if clearance not in (None, Clearance.TRUSTED, Clearance.APPROVED):
            line += f" · {clearance}"
        lines.append(redact(line))
    return lines


def warn_mixed_providers(session: "Session") -> None:
    remote = remote_when_mixed(session.models)
    if remote:
        places = ", ".join(
            dict.fromkeys(f"{m.alias} ({m.provider.base_url})" for m in remote if m.provider)
        )
        session.display.notice_now(
            "This session mixes local and remote providers: evidence and conversation history "
            f"sent to {places} leave this machine.",
            style="bold yellow",
        )


async def disclose_model_change(session: "Session") -> str | None:
    """Say so before anything is sent when the conversation goes on with another model, or
    with the same model reference at another endpoint. Returns the earlier model, if another."""
    current = session.config.models.lead
    last = await _last_lead_call(session)
    if current is None or last is None:
        return None
    use = session.lead_use
    earlier, earlier_endpoint = last.model, last.endpoint
    endpoint = None if use is None else use.endpoint
    # A new alias names its provider itself; the same alias may point somewhere else now.
    moved = (
        _alias(earlier) == _alias(current)
        and earlier_endpoint is not None
        and endpoint is not None
        and earlier_endpoint != endpoint
    )
    if earlier == current and not moved:
        return None
    if moved:
        notice = (
            f"The conversation so far used {earlier} at {earlier_endpoint}; this session "
            f"continues it with {current} at {endpoint}."
        )
    else:
        notice = (
            f"The conversation so far used {earlier}; this session continues it with {current}."
        )
    try:
        cleared = session.provider_gate.is_cleared(use)
    except ApprovalError:
        cleared = False
    if use is not None and not cleared:
        notice += (
            f" Its history goes to {use.alias} ({use.endpoint}) only once you approve that "
            "provider."
        )
    session.display.notice_now(notice, style="yellow")
    return earlier if earlier != current else None


async def _last_lead_call(session: "Session") -> UsageRecord | None:
    """The usage record of the lead model's last answer on this investigation's thread,
    if it has one."""
    thread = {"configurable": {"thread_id": investigation_thread_id(session.investigation)}}
    if await session.checkpointer.aget_tuple(thread) is None:
        return None
    return await session.store.latest_usage_outside_leads(
        session.investigation, role=ModelRole.LEAD.value
    )


def show_endpoints(session: "Session") -> None:
    """Each model's endpoint, route and approval, as the session resolved them at open."""
    if not session.models:
        session.echo("Models: none (no lead model)")
        return
    session.echo("Models:")
    for model in session.models:
        session.echo(f"  {model.reference} for {', '.join(model.users)}")
        route = model_route(model, session.config)
        if model.provider is None:
            session.echo(f"    {route}", style="yellow")
        else:
            session.echo(f"    {model.provider.base_url} · {route} · {_clearance(session, model)}")


def _clearance(session: "Session", model: ModelInUse) -> Clearance | str | None:
    """Whether `model`'s provider is trusted, approved or needs approval; `None` without a
    provider."""
    if model.provider is None:
        return None
    try:
        return session.provider_gate.clearance(model.alias, model.provider.base_url)
    except ApprovalError:
        return "approval unknown"


def _alias(model: str) -> str | None:
    try:
        return parse_model_reference(model)[0]
    except ValueError:
        return None
