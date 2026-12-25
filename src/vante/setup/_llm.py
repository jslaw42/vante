"""Setup's LLM step: a provider, its key and the lead model (ADR-0028)."""

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import keyring.errors

from vante.config import (
    Config,
    ConfigError,
    ModelRole,
    is_loopback_url,
    load_config,
    setting_source,
)
from vante.doctor import Check, Status, probe_check, provider_check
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
from vante.setup._global_config import SetupError, write_provider
from vante.setup._prompter import Prompter
from vante.setup._questions import ask_alias, ask_base_url, ask_model


class LlmStep:
    """Setup's LLM step: one provider and the lead model when none is configured, a key for
    each provider in use that has none, and the connection check if asked for (ADR-0028)."""

    def __init__(self, prompter: Prompter, path: Path) -> None:
        self._prompter = prompter
        self._path = path
        self._checks: list[Check] = []
        self._entered: dict[str, str] = {}
        """The keys typed this run, by alias; none is stored until the check, if any, ran."""

    def run(self, config: Config, *, test_llm: bool) -> bool:
        configured = config.models.lead is None
        if configured:
            if not self._guide(config):
                self._prompter.report(None, self._checks)
                return False
            config = load_config()
        self._ask_missing_keys(config)
        probes = {}
        if test_llm or ((configured or self._entered) and self._wants_connection_check()):
            probes = self._probe(config)
        self._store_keys_and_check_rest(config, probes)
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

    def _ask_missing_keys(self, config: Config) -> None:
        """Ask for the key of each provider in use that needs one and has none."""
        for alias in configured_providers(config):
            provider = config.providers.get(alias)
            if self._handled(alias) or provider is None or not provider.auth:
                continue
            if provider_key_source(alias, config) is None:
                self._ask_key(alias, provider.base_url)

    def _wants_connection_check(self) -> bool:
        return self._prompter.confirm(
            "Check the connection now? Setup sends each provider one GET of its models "
            "list, never a prompt.",
            default=False,
        )

    def _probe(self, config: Config) -> dict[str, ProbeResult]:
        """Check the connection to each defined provider in use, with the key typed for it."""
        return {
            alias: probe_provider(alias, config, key=self._entered.get(alias))
            for alias in configured_providers(config)
            if alias in config.providers
        }

    def _store_keys_and_check_rest(self, config: Config, probes: Mapping[str, ProbeResult]) -> None:
        """Store the keys typed this run, and check the providers that needed none."""
        for alias in configured_providers(config):
            if alias in self._entered:
                self._store(alias, config, probes.get(alias))
            elif not self._handled(alias):
                self._checks.append(provider_check(alias, config))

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
        alias = ask_alias(prompter)
        existing = config.providers.get(alias)
        if existing is None:
            base_url = ask_base_url(prompter, self._path)
            auth = prompter.confirm(
                f"Does {base_url} need an API key?", default=not is_loopback_url(base_url)
            )
            if auth:
                self._ask_key(alias, base_url)
        else:
            source = setting_source(f"providers.{alias}.base_url")
            prompter.say(f"Using the provider {alias} ({existing.base_url}) from {source}.")
            base_url = None
            if existing.auth and provider_key_source(alias, config) is None:
                self._ask_key(alias, existing.base_url)
            auth = existing.auth
        lead = f"{alias}:{ask_model(prompter, alias)}"
        try:
            write_provider(self._path, alias, lead, base_url=base_url, auth=auth)
        except SetupError as error:
            self._checks.append(Check(name="config", status=Status.FAILED, detail=str(error)))
            return False
        what = "lead model" if base_url is None else f"provider {alias} and lead model"
        detail = f"saved {what} {lead} to {self._path}"
        self._checks.append(Check(name="config", status=Status.OK, detail=detail))
        return True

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
