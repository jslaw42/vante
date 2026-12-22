"""What every settings section is built on."""

import json

from pydantic import BaseModel, ConfigDict

from vante.errors import VanteError


class ConfigError(VanteError):
    """A config source holds a key that isn't allowed there, or a value that isn't valid."""


class Section(BaseModel):
    """A table of settings. It refuses unknown keys."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def parse_json_list(value: object) -> object:
    # An environment variable can only spell a list as JSON.
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        raise ValueError("must be a list, spelled as a JSON array in the environment") from None
