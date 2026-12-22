"""`vante providers`: the LLM providers and their approvals."""

from pathlib import Path
from typing import Annotated

import typer

from vante.approvals import Approvals, sharing_warning, trusted_providers
from vante.cli._configuration import current_config
from vante.cli._output import echo, fail
from vante.config import define_provider_advice, global_config_path, load_config
from vante.project import find_project
from vante.providers import provider_summaries

providers = typer.Typer(
    no_args_is_help=True, help="Show LLM providers and approve them for the current project."
)


@providers.command("list")
def providers_list() -> None:
    """List the configured LLM providers: endpoint, where the key comes from (never the key),
    transport, streaming, the roles that use each and where it is defined. Sends nothing."""
    config = current_config()
    summaries = provider_summaries(config)
    if not summaries:
        echo(
            "No providers are configured; run `vante setup`, or define [providers.<alias>] in "
            f"{global_config_path()}"
        )
        return
    for summary in summaries:
        roles = ", ".join(summary.roles) or "no role"
        echo(f"{summary.alias}  {summary.base_url}")
        echo(f"  key: {summary.key}")
        echo(f"  transport: {summary.transport}")
        echo(f"  streaming: {'on' if summary.streaming else 'off'}")
        echo(f"  used by: {roles}")
        echo(f"  defined in: {summary.defined_in or 'unknown'}")


@providers.command("approvals")
def providers_approvals() -> None:
    """List the provider approvals of the current project."""
    project = find_project(Path.cwd())
    config = load_config(project_dir=project)
    approvals = Approvals().for_project(project)
    if not approvals:
        echo(f"No provider approvals for the project {project}.")
        return
    echo(f"Provider approvals for the project {project}:")
    for approval in approvals:
        provider = config.providers.get(approval.alias)
        note = ""
        if provider is None:
            note = " (no longer defined)"
        elif provider.base_url != approval.endpoint:
            note = f" (now points to {provider.base_url}, so vante asks again)"
        echo(f"  {approval.alias}  {approval.endpoint}  approved {approval.approved_at}{note}")


@providers.command("approve")
def providers_approve(
    name: Annotated[str, typer.Argument(help="The provider alias to approve, e.g. openrouter.")],
) -> None:
    """Approve one provider for the current project, for example ahead of unattended work."""
    project = find_project(Path.cwd())
    config = load_config(project_dir=project)
    provider = config.providers.get(name)
    if provider is None:
        fail(f"no provider named {name!r} is defined; {define_provider_advice(name)}")
    if (name, provider.base_url) in trusted_providers(config):
        echo(
            f"{name} ({provider.base_url}) is a trusted provider: your global role "
            "defaults select it, so it needs no approval."
        )
        return
    Approvals().approve(project, name, provider.base_url)
    echo(f"Approved {name} ({provider.base_url}) for the project {project}.")
    echo(sharing_warning())
    echo(f"To withdraw it, run `vante providers revoke {name}`.")


@providers.command("revoke")
def providers_revoke(
    name: Annotated[str, typer.Argument(help="The provider alias to revoke, e.g. openrouter.")],
) -> None:
    """Withdraw the current project's approval of one provider."""
    project = find_project(Path.cwd())
    removed = Approvals().revoke(project, name)
    if removed:
        echo(f"Revoked the approval of {name} for the project {project}.")
    else:
        echo(f"{name} has no approval for the project {project}; nothing to revoke.")
