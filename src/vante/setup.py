"""`vante setup`: a fresh machine to ready in one step, and safe to run again (design §2).

`run_setup` checks the container runtime with `vante doctor`'s checks, shows how much the
pinned images that aren't pulled yet download and pulls them through `vante tools pull`'s
code, and gets the LLM ready (ADR-0028). Without a lead model it asks for one provider (an
alias, the API base URL, whether it needs a key, the key) and the model ID, and writes the
provider and ``[models] lead`` to the global config. For each provider in use that needs a
key and has none, it asks for the key and stores it in the OS keychain, bound to the
endpoint. Each step shows what is done already and asks only about the rest.

The key goes only into the OS keychain: never into the global config, a log or the output.
Without a usable keychain, setup explains how to set the ``VANTE_*`` variable instead and
writes the key nowhere. Nothing reaches a provider unless the analyst opts into the
connection check (``--test-llm``, or a yes to the question): one
`vante.llm_transport.probe_provider` GET of the models list, over the LLM's route, never an
inference request. Setup saves the settings whatever the check finds, so a provider can be set
up before its server is running; a key the endpoint refuses is stored only if the analyst keeps
it anyway.
"""

import asyncio
import copy
import os
import tempfile
import tomllib
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import keyring.errors
import tomlkit
import tomlkit.exceptions

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage, download_size
from vante.adapters.registry import Registry
from vante.config import (
    PROVIDER_ALIAS,
    Config,
    ConfigError,
    ModelRole,
    is_loopback_host,
    load_config,
    normalize_base_url,
    parse_model_id,
    setting_source,
)
from vante.container_runner import ContainerCli, PullError
from vante.doctor import (
    Check,
    Runtime,
    Status,
    check_runtime,
    ignored_variables,
    probe_check,
    provider_check,
)
from vante.keys import (
    configured_providers,
    keychain_chains_a_file_keyring,
    keychain_entry,
    keychain_usable,
    provider_account,
    provider_key_path,
    provider_key_source,
    provider_key_variable,
    store_provider_key,
)
from vante.llm_transport import ProbeResult, ProbeStatus, probe_provider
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

    def ask(self, question: str) -> str:
        """Ask for a line of text, shown as it is typed."""
        ...

    def confirm(self, question: str, *, default: bool = True) -> bool:
        """Ask a yes-or-no question whose answer is `default` unless the analyst says
        otherwise."""
        ...

    def secret(self, question: str) -> str:
        """Ask for a secret without echoing it."""
        ...


class SetupError(Exception):
    """Setup can't write the global config without changing what else it says."""


def run_setup(
    prompter: Prompter,
    *,
    registry: Registry,
    containers: ContainerCli,
    config: Config,
    global_config: Path,
    env: Mapping[str, str] | None = None,
    minimal: bool = False,
    test_llm: bool = False,
) -> bool:
    """Take this machine to ready under the global `config`, and say whether it is.

    `global_config` is the file a new provider and the lead model are written to. `env` is the
    process environment `config` was loaded from; the real one when `None`. `minimal` skips
    the images. `test_llm` checks the connection to each provider in use without asking;
    otherwise setup offers the check only after the analyst entered something, and never
    sends anything unless they say yes.
    """
    runtime = asyncio.run(check_runtime(containers, Path(config.container.cli).name))
    prompter.report("Container runtime", runtime.checks)
    images = _images(prompter, registry, containers, config, runtime, minimal=minimal)
    prompter.report("LLM provider", ignored_variables(env))
    llm = _LlmStep(prompter, global_config, env).run(config, test_llm=test_llm)
    return runtime.usable and images and llm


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


class _LlmStep:
    """Setup's LLM step: one provider and the lead model when none is configured, a key for
    each provider in use that has none, and the connection check if asked for (ADR-0028)."""

    def __init__(self, prompter: Prompter, path: Path, env: Mapping[str, str] | None) -> None:
        self._prompter = prompter
        self._path = path
        self._env = env
        self._checks: list[Check] = []
        self._entered: dict[str, str] = {}
        """The keys typed this run, by alias; none is stored until the check, if any, ran."""

    def run(self, config: Config, *, test_llm: bool) -> bool:
        configured = False
        if config.models.lead is None:
            if not self._guide(config):
                self._prompter.report(None, self._checks)
                return False
            config = load_config(env=self._env)
            configured = True
        for alias in configured_providers(config):
            provider = config.providers.get(alias)
            if self._handled(alias) or provider is None or not provider.auth:
                continue
            if provider_key_source(alias, config, env=self._env) is None:
                self._ask_key(alias, provider.base_url)
        probes = {}
        if test_llm or (
            (configured or self._entered)
            and self._prompter.confirm(
                "Check the connection now? Setup sends each provider one GET of its models "
                "list, never a prompt.",
                default=False,
            )
        ):
            probes = {
                alias: probe_provider(alias, config, key=self._entered.get(alias))
                for alias in configured_providers(config)
                if alias in config.providers
            }
        for alias in configured_providers(config):
            if alias in self._entered:
                self._store(alias, config, probes.get(alias))
            elif not self._handled(alias):
                self._checks.append(provider_check(alias, config, self._env))
        self._prompter.report(None, self._checks)
        models = _models(self._prompter, config)
        connection = [_probe_check(alias, result) for alias, result in probes.items()]
        if connection:
            self._prompter.report("Connection check", connection)
        return (
            models
            and all(check.status is Status.OK for check in self._checks)
            and all(check.status is not Status.FAILED for check in connection)
        )

    def _handled(self, alias: str) -> bool:
        """Whether setup already took a key for `alias` this run, or said why it couldn't."""
        return alias in self._entered or any(check.name == alias for check in self._checks)

    def _guide(self, config: Config) -> bool:
        """Ask for one provider and the lead model and write them to the global config."""
        prompter = self._prompter
        prompter.say(
            "No lead model is configured. Setup configures one provider and the model the lead "
            f"agent uses, in {self._path}; add more providers and per-role models there "
            "yourself."
        )
        alias = self._ask_alias()
        existing = config.providers.get(alias)
        if existing is None:
            base_url = self._ask_base_url()
            auth = prompter.confirm(
                f"Does {base_url} need an API key?",
                default=not is_loopback_host(urlsplit(base_url).hostname or ""),
            )
            if auth:
                self._ask_key(alias, base_url)
        else:
            source = setting_source(f"providers.{alias}.base_url", env=self._env)
            prompter.say(f"Using the provider {alias} ({existing.base_url}) from {source}.")
            base_url = None
            if existing.auth and provider_key_source(alias, config, env=self._env) is None:
                self._ask_key(alias, existing.base_url)
            auth = existing.auth
        lead = f"{alias}:{self._ask_model(alias)}"
        try:
            write_provider(self._path, alias, lead, base_url=base_url, auth=auth)
        except SetupError as error:
            self._checks.append(Check(name="config", status=Status.FAILED, detail=str(error)))
            return False
        what = "lead model" if base_url is None else f"provider {alias} and lead model"
        detail = f"saved {what} {lead} to {self._path}"
        self._checks.append(Check(name="config", status=Status.OK, detail=detail))
        return True

    def _ask_alias(self) -> str:
        while True:
            alias = self._prompter.ask("Provider name (for example openrouter or ollama)").strip()
            if PROVIDER_ALIAS.fullmatch(alias):
                return alias
            self._prompter.say(
                "A provider name starts with a lowercase letter and uses lowercase letters, "
                "digits and single underscores, for example work_gateway."
            )

    def _ask_base_url(self) -> str:
        while True:
            answer = self._prompter.ask(
                "API base URL, including its path prefix (for example https://openrouter.ai/api/v1)"
            ).strip()
            try:
                base_url = normalize_base_url(answer)
            except ValueError as error:
                self._prompter.say(f"The base URL {error}.")
                continue
            host = urlsplit(base_url).hostname or ""
            if base_url.startswith("https://") or is_loopback_host(host):
                return base_url
            self._prompter.say(
                "Plain http:// is allowed only to localhost or a loopback address; use "
                f"https://, or define the provider in {self._path} yourself with "
                "allow_insecure = true."
            )

    def _ask_model(self, alias: str) -> str:
        while True:
            model = self._prompter.ask(
                f"Model ID for the lead agent, exactly as {alias} names it"
            ).strip()
            try:
                parse_model_id(f"{alias}:{model}")
            except ValueError:
                self._prompter.say("A model ID can't be empty or contain spaces.")
                continue
            return model

    def _ask_key(self, alias: str, base_url: str) -> None:
        """Ask for `alias`'s key and keep it for storing, or say why setup can't take one."""
        if not keychain_usable():
            self._checks.append(_no_keychain(alias))
            return
        question = f"API key for provider {alias} ({base_url}) (input is hidden)"
        key = self._prompter.secret(question).strip()
        if not key:
            detail = "no key entered; run `vante setup` again to enter one"
            self._checks.append(Check(name=alias, status=Status.FAILED, detail=detail))
            return
        register_secret(provider_key_path(alias), key)  # checking it may echo it (ADR-0014)
        self._entered[alias] = key

    def _store(self, alias: str, config: Config, probe: ProbeResult | None) -> None:
        """Store the key typed for `alias`; if the endpoint refused it, only when the analyst
        keeps it anyway, for example for a server whose keys aren't set up yet."""
        refused = probe is not None and probe.status is ProbeStatus.AUTH_REJECTED
        if refused and not self._prompter.confirm(
            f"{alias} refused the key. Keep the key anyway?", default=False
        ):
            detail = (
                "key not stored: the endpoint refused it; run `vante setup` again to enter another"
            )
            self._checks.append(Check(name=alias, status=Status.FAILED, detail=detail))
            return
        base_url = config.providers[alias].base_url
        try:
            store_provider_key(alias, base_url, self._entered[alias])
        except keyring.errors.KeyringError:
            self._checks.append(_no_keychain(alias))
            return
        detail = f"key stored in {keychain_entry(provider_account(alias, base_url))}"
        if refused:
            detail += " although the endpoint refused it"
        status = Status.WARNING if refused else Status.OK
        self._checks.append(Check(name=alias, status=status, detail=detail))


def _probe_check(alias: str, result: ProbeResult) -> Check:
    """What the connection check found; setup saved the settings whatever it found."""
    check = probe_check(alias, result)
    if result.status is ProbeStatus.UNREACHABLE:
        return replace(
            check,
            status=Status.WARNING,
            detail=f"{check.detail}; setup saved the settings anyway; run `vante doctor "
            "--test-llm` once the endpoint is up",
        )
    if result.status is ProbeStatus.REFUSED:
        return replace(check, detail=f"{check.detail}; setup saved the settings anyway")
    return check


def write_provider(
    path: Path, alias: str, lead: str, *, base_url: str | None = None, auth: bool = True
) -> None:
    """Set ``[models] lead`` to `lead` in the config file `path` and, given a `base_url`,
    define ``[providers.<alias>]`` there. Leaves everything else in the file as it is,
    comments included.

    Raises `SetupError` when the file can't take them without changing what else it says.
    """
    path = path.resolve()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    try:
        before = tomllib.loads(text)
        document = tomlkit.parse(text)
    except (tomllib.TOMLDecodeError, tomlkit.exceptions.ParseError) as error:
        raise SetupError(f"{path} isn't valid TOML: {error}") from None
    expected = copy.deepcopy(before)
    wanted = ['[models] lead = "' + lead + '"']
    entry = {"base_url": base_url} if auth else {"base_url": base_url, "auth": False}
    if base_url is not None:
        expected.setdefault("providers", {})[alias] = entry
        wanted.insert(0, f"[providers.{alias}] with base_url = {base_url!r}")
    expected.setdefault("models", {})["lead"] = lead
    refusal = SetupError(
        f"vante can't write to {path} without changing what else it says; add "
        f"{' and '.join(wanted)} yourself"
    )
    try:
        if base_url is not None:
            _table(document, "providers", super_table=True)[alias] = tomlkit.item(entry)
        _table(document, "models")["lead"] = lead
        updated = tomlkit.dumps(document)
    except (ValueError, TypeError, tomlkit.exceptions.TOMLKitError):
        # tomlkit can't put a table where the file has something else, such as an inline table.
        raise refusal from None
    if tomllib.loads(updated) != expected:
        raise refusal
    _replace(path, updated)


def _table(
    document: tomlkit.TOMLDocument, key: str, *, super_table: bool = False
) -> MutableMapping[str, Any]:
    table = document.get(key)
    if table is None:
        table = tomlkit.table(is_super_table=super_table)
        document[key] = table
    if not isinstance(table, MutableMapping):
        raise TypeError(f"{key} isn't a table")
    return table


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


def _no_keychain(alias: str) -> Check:
    variable = provider_key_variable(alias)
    if keychain_chains_a_file_keyring():
        return Check(
            name=alias,
            status=Status.FAILED,
            detail="your keyring chains a file keyring, such as one from keyrings.alt, that "
            "could write the key to disk, so setup stored the key nowhere; set "
            f"PYTHON_KEYRING_BACKEND to your OS keychain's backend, or set {variable} in your "
            "environment instead",
        )
    return Check(
        name=alias,
        status=Status.FAILED,
        detail=f"no usable OS keychain here, so setup stored the key nowhere; set {variable} "
        "in your environment instead, for example in your shell profile",
    )


def _models(prompter: Prompter, config: Config) -> bool:
    """Show each role's effective model, and whether a lead model is configured."""
    title = "Models"
    try:
        roles = ", ".join(f"{role} {config.models.for_role(role)}" for role in ModelRole)
    except ConfigError as error:
        prompter.report(title, [Check(name="models", status=Status.FAILED, detail=str(error))])
        return False
    prompter.report(title, [Check(name="models", status=Status.OK, detail=roles)])
    return True
