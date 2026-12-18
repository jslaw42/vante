"""`vante setup`: a fresh machine to ready in one step, and safe to run again (design §2).

`run_setup` checks the container runtime with `vante doctor`'s checks, shows how much the
pinned images that aren't pulled yet download and pulls them through `vante tools pull`'s
code, stores the LLM provider's API key in the OS keychain once one cheap authenticated
request has accepted it, and writes default models to the global config where it names none
(ADR-0020, ADR-0025). Each step shows what is done already and asks only about the rest.

The key goes only into the OS keychain: never into the global config, a log or the output.
Without a usable keychain, setup explains how to set the ``VANTE_*`` variable instead and
writes the key nowhere. Besides the image pulls, the key check is the only thing that reaches
the network, and it goes through `vante.llm.chat_model`, so it takes the LLM's egress.
"""

import asyncio
import os
import tempfile
import tomllib
from collections.abc import Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Protocol

import keyring.errors
import tomlkit
import tomlkit.exceptions

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage, download_size
from vante.adapters.registry import Registry
from vante.config import Config, ModelRole, ModelsSettings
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
    PROVIDER_NAMES,
    configured_providers,
    keychain_chains_a_file_keyring,
    keychain_entry,
    keychain_usable,
    provider_account,
    provider_key_variable,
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


class SetupError(Exception):
    """Setup can't do a step without risking what the analyst already has."""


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
    providers = [
        _provider(prompter, provider, config, env, verify=verify)
        for provider in configured_providers(config)
    ]
    models = _models(prompter, global_config)
    return runtime.usable and images and all(providers) and models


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
    provider: str,
    config: Config,
    env: Mapping[str, str] | None,
    *,
    verify: bool,
) -> bool:
    """Make sure `provider`'s key resolves, asking for one and storing it if it doesn't."""
    ignored = ignored_variables(provider, env)
    configured = provider_key_check(provider, config, env)
    if configured.status is Status.OK:
        prompter.report("LLM provider", [*ignored, configured])
        return True
    prompter.report("LLM provider", ignored)
    if not keychain_usable():
        prompter.report(None, [_no_keychain(provider)])
        return False
    key = prompter.secret(f"{PROVIDER_NAMES[provider]} API key (input is hidden)").strip()
    if key:
        register_secret(provider_account(provider), key)  # verifying it may echo it (ADR-0014)
    if not key:
        detail = "no key entered; run `vante setup` again to enter one"
        prompter.report(None, [Check(name=provider, status=Status.FAILED, detail=detail)])
        return False
    if verify:
        from vante import llm  # loads LangChain, which only this step needs

        problem = llm.check_provider_key(provider, key, config)
        if problem is not None:
            detail = f"not stored: {problem}"
            prompter.report(None, [Check(name=provider, status=Status.FAILED, detail=detail)])
            return False
    try:
        store_provider_key(provider, key)
    except keyring.errors.KeyringError:
        prompter.report(None, [_no_keychain(provider)])
        return False
    checked = "the key works; stored" if verify else "stored without checking it (--no-verify)"
    detail = f"{checked} in {keychain_entry(provider_account(provider))}"
    prompter.report(None, [Check(name=provider, status=Status.OK, detail=detail)])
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


def _models(prompter: Prompter, path: Path) -> bool:
    title = "Global config"
    try:
        written = write_default_models(path)
    except (SetupError, OSError) as error:
        prompter.report(title, [Check(name="models", status=Status.FAILED, detail=str(error))])
        return False
    if not written:
        detail = f"{path} names a model for every role"
    else:
        detail = f"wrote the defaults for {_join(written)} to {path}"
    prompter.report(title, [Check(name="models", status=Status.OK, detail=detail)])
    return True


def write_default_models(path: Path) -> tuple[str, ...]:
    """Add the default model of every role `path`'s ``[models]`` doesn't name, and return
    those roles. Leaves everything already in the file as it is, comments included.

    Raises `SetupError` when the file can't take them without changing what it says.
    """
    path = path.resolve()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        before = tomllib.loads(text)
        document = tomlkit.parse(text)
    except (tomllib.TOMLDecodeError, tomlkit.exceptions.ParseError) as error:
        raise SetupError(f"{path} isn't valid TOML: {error}") from None
    models = document.get("models")
    if models is None:
        models = tomlkit.table()
        document["models"] = models
    if not isinstance(models, MutableMapping):
        raise SetupError(f"{path}: models isn't a table")
    defaults = ModelsSettings()
    missing = tuple(role.value for role in ModelRole if role.value not in models)
    if not missing:
        return ()
    for role in missing:
        models[role] = defaults.for_role(ModelRole(role))
    updated = tomlkit.dumps(document)
    expected = {
        **before,
        "models": {
            **before.get("models", {}),
            **{r: defaults.for_role(ModelRole(r)) for r in missing},
        },
    }
    if tomllib.loads(updated) != expected:
        raise SetupError(
            f"vante can't add the default models to {path} without changing what else it says; "
            f"add {_join(missing)} under [models] yourself"
        )
    _replace(path, updated)
    return missing


def _replace(path: Path, text: str) -> None:
    """Write `path` all at once, keeping its permissions; a new file is readable only by you."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(text)
        Path(temporary).chmod(mode)
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _join(items: Sequence[str]) -> str:
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"
