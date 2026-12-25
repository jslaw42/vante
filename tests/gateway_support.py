"""A provider `gateway` in the global config, which a `FakeEndpoint` stands in for."""

from pathlib import Path

import pytest
from config_support import global_config


def configure_gateway(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    key: str = "sk-gw-test",
    streaming: bool = True,
) -> None:
    """Make `gateway:big-model` the lead model, at an endpoint that streams or doesn't."""
    global_config(
        tmp_path,
        '[providers.gateway]\nbase_url = "https://gateway.example/v1"\n'
        f"streaming = {str(streaming).lower()}\n",
    )
    monkeypatch.setenv("VANTE_MODELS__LEAD", "gateway:big-model")
    monkeypatch.setenv("VANTE_PROVIDERS__GATEWAY__API_KEY", key)
