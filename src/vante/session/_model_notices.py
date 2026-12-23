"""What the session tells the analyst about its models and where their requests go."""

from dataclasses import dataclass
from typing import Any

from vante.agents import OpenProject, investigation_thread_id
from vante.approvals import ApprovalError, Clearance, ProviderGate, ProviderUse
from vante.config import Config, ModelRole, parse_model_reference
from vante.providers import ModelInUse, model_route, remote_when_mixed
from vante.session._rendering import Display, redact
from vante.store import UsageRecord


@dataclass(frozen=True, kw_only=True)
class SessionModels:
    """The models a session may call, as resolved when it opened (ADR-0028)."""

    config: Config
    in_use: tuple[ModelInUse, ...]
    lead_use: ProviderUse | None
    """The lead model's provider, which chat and report turns must clear first."""
    gate: ProviderGate
    """Clears providers for chat, report turns and every lead's specialist."""

    async def clear_lead(self) -> None:
        """Clear the lead model's provider, asking if needed; raise unless it is approved."""
        await self.gate.clear(self.lead_use)

    def clearance(self, model: ModelInUse) -> Clearance | str | None:
        """Whether `model`'s provider is trusted, approved or needs approval; `None` without a
        provider."""
        if model.provider is None:
            return None
        try:
            return self.gate.clearance(model.alias, model.provider.base_url)
        except ApprovalError:
            return "approval unknown"


def model_lines(models: SessionModels) -> list[str]:
    """One redacted line per model: who calls it, how its requests travel, and whether its
    provider still needs approval."""
    lines: list[str] = []
    for model in models.in_use:
        route = model_route(model, models.config)
        line = f"{model.reference} for {', '.join(model.users)} · {route}"
        clearance = models.clearance(model)
        if clearance not in (None, Clearance.TRUSTED, Clearance.APPROVED):
            line += f" · {clearance}"
        lines.append(redact(line))
    return lines


def warn_mixed_providers(models: SessionModels, display: Display) -> None:
    remote = remote_when_mixed(models.in_use)
    if remote:
        places = ", ".join(
            dict.fromkeys(f"{m.alias} ({m.provider.base_url})" for m in remote if m.provider)
        )
        display.notice_now(
            "This session mixes local and remote providers: evidence and conversation history "
            f"sent to {places} leave this machine.",
            style="bold yellow",
        )


def disclose_model_change(
    models: SessionModels, last: UsageRecord | None, display: Display
) -> str | None:
    """Say so before anything is sent when the conversation goes on with another model, or
    with the same model reference at another endpoint. `last` is the conversation's last lead
    model call. Returns the earlier model, if another."""
    current = models.config.models.lead
    if current is None or last is None:
        return None
    use = models.lead_use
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
        cleared = models.gate.is_cleared(use)
    except ApprovalError:
        cleared = False
    if use is not None and not cleared:
        notice += (
            f" Its history goes to {use.alias} ({use.endpoint}) only once you approve that "
            "provider."
        )
    display.notice_now(notice, style="yellow")
    return earlier if earlier != current else None


async def last_lead_call(opened: OpenProject, investigation: str) -> UsageRecord | None:
    """The usage record of the lead model's last answer on `investigation`'s thread, if it
    has one."""
    thread: Any = {"configurable": {"thread_id": investigation_thread_id(investigation)}}
    if await opened.checkpointer.aget_tuple(thread) is None:
        return None
    return await opened.store.latest_usage_outside_leads(investigation, role=ModelRole.LEAD.value)


def show_endpoints(models: SessionModels, display: Display) -> None:
    """Each model's endpoint, route and approval, as the session resolved them at open."""
    if not models.in_use:
        display.echo("Models: none (no lead model)")
        return
    display.echo("Models:")
    for model in models.in_use:
        display.echo(f"  {model.reference} for {', '.join(model.users)}")
        route = model_route(model, models.config)
        if model.provider is None:
            display.echo(f"    {route}", style="yellow")
        else:
            display.echo(f"    {model.provider.base_url} · {route} · {models.clearance(model)}")


def _alias(model: str) -> str | None:
    try:
        return parse_model_reference(model)[0]
    except ValueError:
        return None
