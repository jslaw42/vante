"""The questions setup asks about a provider and the lead model, asked until answered."""

from pathlib import Path

from vante.config import (
    PROVIDER_ALIAS,
    is_plain_http_off_loopback,
    normalize_base_url,
    parse_model_reference,
)
from vante.setup._prompter import Prompter


def ask_alias(prompter: Prompter) -> str:
    """The name of the provider to configure."""
    while True:
        alias = prompter.ask("Provider name (for example openrouter or ollama)").strip()
        if PROVIDER_ALIAS.fullmatch(alias):
            return alias
        prompter.say(
            "A provider name starts with a lowercase letter and uses lowercase letters, "
            "digits and single underscores, for example work_gateway."
        )


def ask_base_url(prompter: Prompter, path: Path) -> str:
    """The provider's API base URL; `path` is the global config, for a URL setup refuses."""
    while True:
        answer = prompter.ask(
            "API base URL, including its path prefix (for example https://openrouter.ai/api/v1)"
        ).strip()
        try:
            base_url = normalize_base_url(answer)
        except ValueError as error:
            prompter.say(f"The base URL {error}.")
            continue
        if not is_plain_http_off_loopback(base_url):
            return base_url
        prompter.say(
            "Plain http:// is allowed only to localhost or a loopback address; use "
            f"https://, or define the provider in {path} yourself with "
            "allow_insecure = true."
        )


def ask_model(prompter: Prompter, alias: str) -> str:
    """The ID of the lead model, as `alias` names it."""
    while True:
        model = prompter.ask(f"Model ID for the lead agent, exactly as {alias} names it").strip()
        try:
            parse_model_reference(f"{alias}:{model}")
        except ValueError:
            prompter.say("A model ID can't be empty or contain spaces.")
            continue
        return model
