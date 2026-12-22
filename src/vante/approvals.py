"""Provider approvals: the trust boundary in front of every LLM provider (ADR-0028).

The providers the analyst's global role defaults select are **trusted**. Any other provider a
project override, an investigation override or a specialist definition picks needs a
**provider approval** before vante sends it anything: the analyst's yes, remembered in
user-local state outside the project and keyed by the resolved project path, the alias and the
normalized endpoint. Moving the project or changing the endpoint asks again; changing the
model on an approved endpoint doesn't.

`ProviderGate` is the one check. Callers build a `ProviderUse` for the model they are about to
call (`provider_use`) and `await gate.clear(use)` before the first request; it returns when the
provider is trusted or approved and raises `ProviderNotApproved` otherwise. A gate without an
``ask`` callback is unattended and fails closed. Nothing here derives consent from the lead
auto-approve policy or from setup's flags.

LangChain-free, so the CLI's provider commands stay light (ADR-0005).
"""

import asyncio
import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from vante.config import (
    Config,
    ConfigError,
    ModelRole,
    parse_model_reference,
    resolve_model,
)
from vante.errors import VanteError

__all__ = [
    "LEAD_AGENT",
    "Approval",
    "ApprovalError",
    "Approvals",
    "AskApproval",
    "Clearance",
    "ProviderGate",
    "ProviderNotApproved",
    "ProviderUse",
    "approvals_path",
    "describe_use",
    "provider_use",
    "sharing_warning",
    "trusted_providers",
]

APPROVALS_NAME = "approvals.json"

type SettingSource = Callable[[str], str | None]


class ApprovalError(VanteError):
    """The approval store can't be read or written."""


class ProviderNotApproved(VanteError):
    """A provider isn't approved for the project, so nothing was sent to it."""


def approvals_path(env: Mapping[str, str] | None = None) -> Path:
    """Where provider approvals live: ``$XDG_STATE_HOME/vante/approvals.json``, else
    ``~/.local/state/vante/approvals.json``. `env` defaults to the process environment."""
    if env is None:
        env = os.environ
    xdg = Path(env.get("XDG_STATE_HOME", ""))
    if not xdg.is_absolute():  # the XDG spec says to ignore an unset, empty or relative value
        home = env.get("HOME", "")
        xdg = (Path(home) if home else Path.home()) / ".local" / "state"
    return xdg / "vante" / APPROVALS_NAME


@dataclass(frozen=True)
class Approval:
    """One remembered provider approval."""

    project: str
    """The resolved project path."""
    alias: str
    endpoint: str
    """The provider's normalized ``base_url`` when it was approved."""
    approved_at: str
    """When, as an ISO 8601 UTC timestamp."""


class Approvals:
    """The approval store: a small JSON file, private to the user, outside every project."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = approvals_path() if path is None else path

    def for_project(self, project: Path) -> list[Approval]:
        """The approvals recorded for `project`, by alias."""
        key = _project_key(project)
        return sorted(
            (a for a in self._read() if a.project == key), key=lambda a: (a.alias, a.endpoint)
        )

    def is_approved(self, project: Path, alias: str, endpoint: str) -> bool:
        key = _project_key(project)
        return any(
            a.project == key and a.alias == alias and a.endpoint == endpoint for a in self._read()
        )

    def approve(self, project: Path, alias: str, endpoint: str) -> Approval:
        """Record that `project` may use `alias` at `endpoint`, replacing an approval of the
        same alias at another endpoint."""
        key = _project_key(project)
        approval = Approval(
            project=key,
            alias=alias,
            endpoint=endpoint,
            approved_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        kept = [a for a in self._read() if (a.project, a.alias) != (key, alias)]
        self._write([*kept, approval])
        return approval

    def revoke(self, project: Path, alias: str) -> list[Approval]:
        """Withdraw every approval of `alias` for `project`; returns what was withdrawn."""
        key = _project_key(project)
        current = self._read()
        removed = [a for a in current if (a.project, a.alias) == (key, alias)]
        if removed:
            self._write([a for a in current if a not in removed])
        return removed

    def _read(self) -> list[Approval]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError as error:
            raise ApprovalError(f"can't read provider approvals at {self.path}: {error}") from None
        try:
            data = json.loads(text)
            return [Approval(**entry) for entry in data["approvals"]]
        except (ValueError, TypeError, KeyError) as error:
            raise ApprovalError(
                f"can't read provider approvals at {self.path}: not a vante approvals file "
                f"({error}); fix or delete it"
            ) from None

    def _write(self, approvals: list[Approval]) -> None:
        text = json.dumps({"approvals": [asdict(a) for a in approvals]}, indent=2) + "\n"
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".approvals-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    file.write(text)
                os.chmod(temporary, 0o600)
                os.replace(temporary, self.path)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
        except OSError as error:
            raise ApprovalError(f"can't write provider approvals at {self.path}: {error}") from None


def _project_key(project: Path) -> str:
    return str(project.resolve())


LEAD_AGENT = "the lead agent"
"""The `ProviderUse.purpose` of chat and report turns."""


@dataclass(frozen=True)
class ProviderUse:
    """A model vante is about to call, and the provider that would receive the request."""

    alias: str
    endpoint: str
    """The provider's normalized ``base_url``."""
    model: str
    """The model reference."""
    purpose: str
    """Who would call it, for example ``the lead agent``."""
    source: str | None
    """Which setting selects the model, for example ``project config /p/vante.toml
    (models.lead)``; `None` when unknown."""


def provider_use(
    config: Config,
    role: ModelRole,
    *,
    purpose: str,
    source: SettingSource,
    model: str | None = None,
    model_source: str | None = None,
) -> ProviderUse | None:
    """The `ProviderUse` for `role` under `config`, or for `model` (a specialist definition's
    model reference, selected by `model_source`) when given.

    `source` answers which layer sets a dotted config key (`vante.config.setting_source`).
    Returns `None` when no request could be sent at all, because no model is configured or the
    model names no defined provider; building the chat model reports that.
    """
    try:
        choice = resolve_model(config, role, model)
    except ConfigError:
        return None
    where = model_source if model is not None else _role_source(role, config, source)
    return ProviderUse(
        alias=choice.alias,
        endpoint=choice.provider.base_url,
        model=choice.reference,
        purpose=purpose,
        source=where,
    )


def _role_source(role: ModelRole, config: Config, source: SettingSource) -> str | None:
    # An unset specialist or report role takes the effective lead, so the lead's setting is
    # what selects it.
    key = f"models.{role.value}"
    if role is not ModelRole.LEAD and config.models.explicit(role) is None:
        key = "models.lead"
    layer = source(key)
    return None if layer is None else f"{layer} ({key})"


def trusted_providers(config: Config) -> frozenset[tuple[str, str]]:
    """The ``(alias, endpoint)`` pairs `config`'s global role defaults select: the global config
    and ``VANTE_*`` alone, after missing roles take the lead (`Config.global_models`)."""
    trusted: set[tuple[str, str]] = set()
    for model in config.global_models.by_role().values():
        alias, _ = parse_model_reference(model)
        if (provider := config.providers.get(alias)) is not None:
            trusted.add((alias, provider.base_url))
    return frozenset(trusted)


def sharing_warning() -> str:
    """What approving a provider means, in one sentence the prompt and the CLI both show."""
    return (
        "Approving lets vante send this project's evidence and conversation history to this "
        "endpoint; whoever runs it, including a gateway that routes requests on, decides "
        "where they go from there."
    )


def describe_use(use: ProviderUse) -> list[str]:
    """The lines shown before asking for approval: source, alias, endpoint, model, warning."""
    _, model_id = parse_model_reference(use.model)
    lines = [f"{_capitalized(use.purpose)} would use a provider this project hasn't approved."]
    if use.source is not None:
        lines.append(f"  Source:   {use.source}")
    lines += [
        f"  Provider: {use.alias}",
        f"  Endpoint: {use.endpoint}",
        f"  Model:    {model_id}",
        sharing_warning(),
    ]
    return lines


def _capitalized(text: str) -> str:
    return text[:1].upper() + text[1:]


type AskApproval = Callable[[ProviderUse], Awaitable[bool]]
"""Asks the analyst whether to approve a provider; `True` only for an affirmative answer."""


class Clearance(StrEnum):
    """Whether a provider may receive requests for a project, and why."""

    TRUSTED = "trusted"
    APPROVED = "approved"
    NEEDS_APPROVAL = "needs approval"


class ProviderGate:
    """Clears each provider use against the trusted providers and the approval store, asking
    the analyst through `ask` when someone can answer.

    `trusted` is the session's or command's snapshot (`trusted_providers` of the config it
    loaded). Approvals are read live, so ``vante providers approve`` and ``revoke`` in another
    terminal take effect at the next request.

    One gate serves one session or command. Questions are serialized, so concurrent leads that
    need the same provider ask once, and a provider the analyst declined is not asked about
    again by this gate (approving it with ``vante providers approve`` still takes effect).
    """

    def __init__(
        self,
        project: Path,
        *,
        trusted: frozenset[tuple[str, str]],
        ask: AskApproval | None = None,
        approvals: Approvals | None = None,
    ) -> None:
        self.project = project.resolve()
        self._ask = ask
        self._trusted = trusted
        self._approvals = Approvals() if approvals is None else approvals
        self._declined: set[tuple[str, str]] = set()
        self._lock = asyncio.Lock()

    def clearance(self, alias: str, endpoint: str) -> Clearance:
        """Whether the provider `alias` at `endpoint` is trusted, approved for this project, or
        needs approval. Raises `ApprovalError` when the approval store can't be read."""
        if (alias, endpoint) in self._trusted:
            return Clearance.TRUSTED
        if self._approvals.is_approved(self.project, alias, endpoint):
            return Clearance.APPROVED
        return Clearance.NEEDS_APPROVAL

    def is_cleared(self, use: ProviderUse | None) -> bool:
        """Whether `use` may go ahead without asking: no provider to send to, a trusted one,
        or one approved for this project at its endpoint."""
        return (
            use is None or self.clearance(use.alias, use.endpoint) is not Clearance.NEEDS_APPROVAL
        )

    async def clear(self, use: ProviderUse | None) -> None:
        """Return once `use` may send requests, asking if needed; raise `ProviderNotApproved`
        when the analyst declines or no one can answer."""
        if use is None or self.is_cleared(use):
            return
        if self._ask is None:
            raise ProviderNotApproved(_refusal(use, "no one is here to approve it"))
        target = (use.alias, use.endpoint)
        async with self._lock:
            # Another lead may have asked while this one waited.
            if self.is_cleared(use):
                return
            if target in self._declined:
                raise ProviderNotApproved(_refusal(use, "you declined it in this session"))
            if not await self._ask(use):
                self._declined.add(target)
                raise ProviderNotApproved(_refusal(use, "you declined it"))
            self._approvals.approve(self.project, *target)


def _refusal(use: ProviderUse, reason: str) -> str:
    return (
        f"nothing was sent to the provider {use.alias!r} ({use.endpoint}), which "
        f"{use.purpose} would use: it isn't approved for this project and {reason}. "
        f"To approve it, run `vante providers approve {use.alias}`."
    )
