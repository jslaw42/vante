"""The diagnosis: every group of checks, in the order they build on each other."""

from collections.abc import Mapping
from pathlib import Path

from vante.adapters.registry import Registry
from vante.doctor._adapters import AdapterChecks
from vante.doctor._checks import Status
from vante.doctor._egress import EgressChecks, profile_uses
from vante.doctor._images import image_checks
from vante.doctor._leftovers import leftover_checks
from vante.doctor._llm import connection_checks, llm_checks, llm_egress_used
from vante.doctor._mount import image_to_mount_with, mount_check
from vante.doctor._report import Report
from vante.doctor._runtime import check_runtime
from vante.doctor._specialists import CheckedCli, specialist_checks
from vante.doctor._surroundings import EffectiveConfig, Machine
from vante.egress import resolve_egress
from vante.specialists import AdapterEnvironment, Specialist


async def diagnose(
    registry: Registry,
    machine: Machine,
    effective: EffectiveConfig,
    *,
    specialists: Mapping[str, Specialist] | None = None,
    test_llm: bool = False,
) -> Report:
    """Check what can run on `machine` under the `effective` config, and remove the stale
    leftovers of earlier runs.

    `specialists` defaults to the built-in specialists validated against `registry`.

    Nothing here talks to an LLM provider unless `test_llm` is set: then each defined provider
    the roles use gets one `probe_provider` request, a GET of its models list (ADR-0028).
    """
    cli, config, project = machine.containers, effective.config, effective.project
    runtime = await check_runtime(cli, Path(config.container.cli).name)
    egress = {
        adapter.name: resolve_egress(config, adapter.name, network=adapter.network)
        for adapter in registry
    }
    images = await image_checks(cli, registry, egress, runtime)
    present = {check.name: check.status is Status.OK for check in images}
    leftovers = await leftover_checks(cli, project, runtime_usable=runtime.usable)
    mount = await mount_check(cli, config, project, runtime, image_to_mount_with(registry, present))
    llm_proxied = llm_egress_used(config)
    uses = profile_uses(registry, config, egress, llm_proxied=llm_proxied)
    egress_checks = EgressChecks(machine, config, runtime, registry.egress_forwarder)
    profiles = {name: await egress_checks.profile(name, use) for name, use in uses.items()}
    adapters = AdapterChecks(
        config=config, runtime=runtime, present=present, mount=mount, profiles=profiles
    )
    return Report(
        runtime=runtime.checks,
        project=(mount,),
        images=images,
        egress=tuple(profile.check for profile in profiles.values()),
        leftovers=leftovers,
        adapters=tuple(adapters.check(adapter, egress[adapter.name]) for adapter in registry),
        specialists=await specialist_checks(
            AdapterEnvironment(
                config, registry, CheckedCli(cli, runtime, registry, present), env=machine.env
            ),
            specialists=specialists,
            source=effective.source,
        ),
        llm=llm_checks(effective, profiles if llm_proxied else None, machine.env),
        llm_connection=connection_checks(config, project) if test_llm else (),
    )
