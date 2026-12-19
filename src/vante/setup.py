"""`vante setup`: a fresh machine to ready in one step, and safe to run again (design §2).

`run_setup` checks the container runtime with `vante doctor`'s checks, shows how much the
pinned images that aren't pulled yet download and pulls them through `vante tools pull`'s
code, and stores the API key of each provider the configured models use in the OS keychain
once the provider's models resource has accepted it (ADR-0020, ADR-0025). Each step shows
what is done already and asks only about the rest.

The key goes only into the OS keychain: never into the global config, a log or the output.
Without a usable keychain, setup explains how to set the ``VANTE_*`` variable instead and
writes the key nowhere. Besides the image pulls, the key check is the only thing that reaches
the network, and it is `vante.llm_transport.probe_provider`, so it takes the LLM's route and
never requests inference.
"""

import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol

import keyring.errors

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage, download_size
from vante.adapters.registry import Registry
from vante.config import Config, ConfigError, ModelRole
from vante.container_runner import ContainerCli, PullError
from vante.doctor import (
    Check,
    Runtime,
    Status,
    check_runtime,
    ignored_variables,
    provider_key_check,
)
from vante.keys import (
    configured_providers,
    keychain_chains_a_file_keyring,
    keychain_entry,
    keychain_usable,
    provider_account,
    provider_key_variable,
    provider_label,
    store_provider_key,
)
from vante.redaction import register_secret
from vante.tools import format_size, pull_image, pull_plan


class Prompter(Protocol):
    """How setup shows its progress and asks its questions: the terminal in `vante setup`."""

    def report(self, title: str | None, checks: Sequence[Check]) -> None:
        """Show the heading `title`, if any, then `checks` below it; `None` continues the
        section before."""
        ...

    def say(self, line: str) -> None:
        """Show one line of text."""
        ...

    def confirm(self, question: str) -> bool:
        """Ask a yes-or-no question whose default is yes."""
        ...

    def secret(self, question: str) -> str:
        """Ask for a secret without echoing it."""
        ...


def run_setup(
    prompter: Prompter,
    *,
    registry: Registry,
    containers: ContainerCli,
    config: Config,
    global_config: Path,
    env: Mapping[str, str] | None = None,
    minimal: bool = False,
    verify: bool = True,
) -> bool:
    """Take this machine to ready under the global `config`, and say whether it is.

    `global_config` is the file default models are written to. `env` is the process
    environment `config` was loaded from; the real one when `None`. `minimal` skips the
    images, and `verify` checks a new key with the provider before storing it.
    """
    runtime = asyncio.run(check_runtime(containers, Path(config.container.cli).name))
    prompter.report("Container runtime", runtime.checks)
    images = _images(prompter, registry, containers, config, runtime, minimal=minimal)
    models = _models(prompter, config, global_config)
    prompter.report("LLM provider", ignored_variables(env))
    providers = [
        _provider(prompter, alias, config, env, verify=verify)
        for alias in configured_providers(config)
    ]
    return runtime.usable and images and models and all(providers)


def _images(
    prompter: Prompter,
    registry: Registry,
    containers: ContainerCli,
    config: Config,
    runtime: Runtime,
    *,
    minimal: bool,
) -> bool:
    """Pull every pinned image that isn't pulled yet, after showing how much that downloads."""
    title = "Images"
    if minimal:
        detail = "skipped (--minimal); `vante tools pull` pulls them when you want them"
        prompter.report(title, [Check(name="images", status=Status.SKIPPED, detail=detail)])
        return True
    if not runtime.usable:
        detail = "not pulled: no usable container runtime"
        prompter.report(title, [Check(name="images", status=Status.SKIPPED, detail=detail)])
        return False
    pinned = pull_plan(registry).images
    try:
        not_pulled = asyncio.run(_not_pulled(containers, pinned))
    except RunnerError as error:
        prompter.report(title, [Check(name="images", status=Status.FAILED, detail=str(error))])
        return False
    if not not_pulled:
        detail = f"all {_count(len(pinned), 'pinned image')} are pulled"
        prompter.report(title, [Check(name="images", status=Status.OK, detail=detail)])
        return True
    prompter.report(title, [])
    machine = _machine(config.container.platform)
    sizes = {name: download_size(image, machine=machine) for name, image in not_pulled}
    width = max(len(name) for name in sizes)
    for name, size in sizes.items():
        prompter.say(f"  {name:<{width}}  {'size unknown' if size is None else format_size(size)}")
    prompter.say(f"  {_total(sizes)}")
    if not prompter.confirm(f"Pull {'it' if len(not_pulled) == 1 else 'them'} now?"):
        detail = "not pulled; `vante tools pull` pulls them when you want them"
        prompter.report(None, [Check(name="images", status=Status.WARNING, detail=detail)])
        return True
    failed = []
    for name, image in not_pulled:
        try:
            asyncio.run(
                pull_image(
                    containers,
                    image,
                    platform=config.container.platform,
                    pulling=lambda name=name, image=image: prompter.say(
                        f"{name}: pulling {image.by_digest}"
                    ),
                    progress=lambda line: prompter.say(f"  {line}"),
                )
            )
        except (PullError, RunnerError) as error:
            failed.append(f"{name}: {error}")
    if failed:
        detail = f"couldn't pull {'; '.join(failed)}; run `vante tools pull` to try again"
        prompter.report(None, [Check(name="images", status=Status.FAILED, detail=detail)])
        return False
    detail = f"pulled {_count(len(not_pulled), 'image')}"
    prompter.report(None, [Check(name="images", status=Status.OK, detail=detail)])
    return True


def _machine(platform: str | None) -> str | None:
    """The architecture in a ``--platform`` such as ``linux/arm64``; `None` for the host's."""
    if platform is None:
        return None
    parts = platform.split("/")
    return parts[1] if len(parts) > 1 else parts[0]


async def _not_pulled(
    containers: ContainerCli, images: Sequence[tuple[str, PinnedImage]]
) -> list[tuple[str, PinnedImage]]:
    return [
        (name, image) for name, image in images if not await containers.has_image(image.by_digest)
    ]


def _total(sizes: Mapping[str, int | None]) -> str:
    known = sum(size for size in sizes.values() if size is not None)
    unknown = [name for name, size in sizes.items() if size is None]
    total = f"{_count(len(sizes), 'image')} to pull, {format_size(known)} to download"
    if unknown:
        total += f" plus {', '.join(unknown)}, whose size is unknown"
    return total


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _provider(
    prompter: Prompter,
    alias: str,
    config: Config,
    env: Mapping[str, str] | None,
    *,
    verify: bool,
) -> bool:
    """Make sure `alias`'s key resolves, asking for one and storing it if it doesn't."""
    configured = provider_key_check(alias, config, env)
    provider = config.providers.get(alias)
    if configured.status is Status.OK or provider is None:
        prompter.report(None, [configured])
        return configured.status is Status.OK
    if not keychain_usable():
        prompter.report(None, [_no_keychain(alias)])
        return False
    question = f"API key for provider {alias} ({provider.base_url}) (input is hidden)"
    key = prompter.secret(question).strip()
    if key:
        register_secret(provider_label(alias), key)  # verifying it may echo it (ADR-0014)
    if not key:
        detail = "no key entered; run `vante setup` again to enter one"
        prompter.report(None, [Check(name=alias, status=Status.FAILED, detail=detail)])
        return False
    if verify:
        from vante.llm_transport import ProbeStatus, probe_provider

        result = probe_provider(alias, config, key=key)
        if result.status is not ProbeStatus.CONNECTED:
            if result.status is ProbeStatus.AUTH_REJECTED:
                problem = "the provider refused the key"
            elif result.status is ProbeStatus.REFUSED:
                problem = result.detail
            else:
                problem = (
                    f"{result.detail}; run `vante setup` again later, or `vante setup "
                    "--no-verify` to store the key without checking it"
                )
            detail = f"not stored: {problem}"
            prompter.report(None, [Check(name=alias, status=Status.FAILED, detail=detail)])
            return False
    try:
        store_provider_key(alias, provider.base_url, key)
    except keyring.errors.KeyringError:
        prompter.report(None, [_no_keychain(alias)])
        return False
    checked = "the key works; stored" if verify else "stored without checking it (--no-verify)"
    detail = f"{checked} in {keychain_entry(provider_account(alias, provider.base_url))}"
    prompter.report(None, [Check(name=alias, status=Status.OK, detail=detail)])
    return True


def _no_keychain(provider: str) -> Check:
    variable = provider_key_variable(provider)
    if keychain_chains_a_file_keyring():
        return Check(
            name=provider,
            status=Status.FAILED,
            detail="your keyring chains a file keyring, such as one from keyrings.alt, that "
            "could write the key to disk, so setup stored the key nowhere; set "
            f"PYTHON_KEYRING_BACKEND to your OS keychain's backend, or set {variable} in your "
            "environment instead",
        )
    return Check(
        name=provider,
        status=Status.FAILED,
        detail=f"no usable OS keychain here, so setup stored the key nowhere; set {variable} "
        "in your environment instead, for example in your shell profile",
    )


def _models(prompter: Prompter, config: Config, path: Path) -> bool:
    """Whether a lead model is configured; vante ships none to default to."""
    title = "Models"
    try:
        roles = ", ".join(f"{role} {config.models.for_role(role)}" for role in ModelRole)
    except ConfigError:
        detail = (
            f"no lead model is configured; define a provider under [providers.<name>] with its "
            f'base_url and set [models] lead = "<name>:<model>" in {path}'
        )
        prompter.report(title, [Check(name="models", status=Status.FAILED, detail=detail)])
        return False
    prompter.report(title, [Check(name="models", status=Status.OK, detail=roles)])
    return True
