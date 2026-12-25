"""The global config as setup reads and writes it."""

import copy
import os
import tempfile
import tomllib
from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit
import tomlkit.exceptions

from vante.config import Config
from vante.errors import VanteError


class SetupError(VanteError):
    """Setup can't write the global config without changing what else it says."""


@dataclass(frozen=True, kw_only=True)
class GlobalConfig:
    """The global config: what it says now, and the file it is written to."""

    config: Config
    path: Path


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
