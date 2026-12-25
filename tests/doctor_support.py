"""Read a doctor report's checks, and the setups several of its tests diagnose."""

from collections.abc import Sequence
from pathlib import Path

import httpx2
from fake_proxy import FakeProxy
from fake_registry import adapters_with_holehe_keys

from vante.adapters.registry import Registry, load_registry
from vante.config import Config
from vante.doctor import Check, Status


def pinned_holehe(tmp_path: Path, *, required_keys: str) -> Registry:
    """A registry with holehe (unproxyable), subfinder and the forwarder pinned."""
    adapters = adapters_with_holehe_keys(tmp_path, required_keys)
    repository = "ghcr.io/jslaw42/vante-adapter"
    lock = tmp_path / "images.lock"
    lock.write_text(
        "[images]\n"
        f'subfinder = "{repository}-subfinder:2.6.7-0123456789ab@sha256:{"ab" * 32}"\n'
        f'holehe = "{repository}-holehe:2.0.0-0123456789ab@sha256:{"cd" * 32}"\n'
        f'egress-forwarder = "{repository}-egress-forwarder:1.0.0-aaaaaaaaaaaa@sha256:{"1" * 64}"\n'
    )
    return load_registry(adapters_dir=adapters, lock=lock)


def statuses(checks: Sequence[Check]) -> dict[str, Status]:
    return {check.name: check.status for check in checks}


def check(checks: Sequence[Check], name: str) -> Check:
    [found] = [c for c in checks if c.name == name]
    return found


PODMAN_INFO = {
    "host": {"os": "linux", "security": {"rootless": True}},
    "version": {"Version": "5.6.1"},
}


LOCAL_PROXY = "http://analyst:s3cret-pass@127.0.0.1:3128"


def proxied(*, profile: str = "local", url: str = LOCAL_PROXY, cli: str = "docker") -> Config:
    """A config defining the proxy profile `local` and selecting `profile`."""
    return Config.model_validate(
        {
            "container": {"cli": cli},
            "egress": {"profile": profile, "profiles": {"local": {"url": url}}},
        }
    )


def proxy(*, reachable: bool = True) -> FakeProxy:
    return FakeProxy(
        handler=lambda request: httpx2.Response(200), protocol="http", reachable=reachable
    )
