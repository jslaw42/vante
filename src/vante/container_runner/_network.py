"""How a run's container reaches the network: directly, or through the egress forwarder.

Under a proxy profile the run is proxied (ADR-0021): the container joins a per-run
`--internal` network, `vante-egress-<token>`, whose only other member is the egress
forwarder, a relay with a second leg on the bridge that passes its traffic to the proxy. The
container gets no DNS of its own (`--dns 127.0.0.1`) and the proxy as `ADAPTER_PROXY`,
pointed at the forwarder's IP. The proxy's address reaches the forwarder only through its
environment, and `ADAPTER_PROXY` reaches the container the same way, so neither is in argv
or the recorded command. A probe from the forwarder checks the proxy is reachable before the
container starts; if it isn't, the run is refused, never sent direct. The forwarder and the
network are removed however the run ends.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass, field

from vante.adapters.base import RunnerError
from vante.adapters.images import PinnedImage
from vante.config import Config
from vante.container_runner._cleanup import tear_down
from vante.container_runner._client import Completed, ContainerCli
from vante.container_runner._daemon import is_native_linux
from vante.container_runner._hardening import HELPER_RESOURCES, Host, refuse_root
from vante.container_runner._output import STDERR_TAIL_LINES, indented
from vante.egress import Egress, is_loopback, proxy_address, proxy_via, shown_proxy

_DIRECT_NETWORK = "bridge"
_SETUP_DEADLINE = 120.0
"""Seconds setting up a proxied run's egress network and forwarder may take. With the kill
and cleanup deadlines it stays inside `LEASE_MARGIN`, so no other vante removes a live run
as stale."""
_LOOPBACK_ALIAS = "host.docker.internal"
"""The name a container reaches the host by, which a loopback proxy is rewritten to."""
_FORWARDER_PORT = 1080
"""Where the egress forwarder listens on the egress network."""
_FORWARDER_PROBE = ("python3", "-I", "-B", "/opt/vante/forwarder.py", "--probe")
_ISOLATED_GATEWAY = (
    "-o",
    "com.docker.network.bridge.gateway_mode_ipv4=isolated",
    "-o",
    "com.docker.network.bridge.gateway_mode_ipv6=isolated",
)
"""An `--internal` network still has a gateway: an address on the host itself, which reaches
every host service listening on all interfaces. Isolated, the network has none (Docker 28)."""
_NO_DNS = "127.0.0.1"
"""The proxied container's DNS server: its own loopback, where nothing answers."""


@dataclass(frozen=True, kw_only=True)
class Route:
    """How a run's container reaches the network: the bridge, or the egress forwarder."""

    network: str
    dns: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    """Variables the container gets by name (`-e NAME`), their values only in the CLI's
    environment."""
    redact: Callable[[str], str] | None = None
    """Hides the proxy's credentials in what the tool writes to stderr, which may log
    `ADAPTER_PROXY`."""

    def redacted(self, stderr: bytes) -> bytes:
        """`stderr` without the proxy's credentials; a direct run's is kept byte for byte."""
        if self.redact is None:
            return stderr
        text = stderr.decode(errors="surrogateescape")
        return self.redact(text).encode(errors="surrogateescape")


_DIRECT_ROUTE = Route(network=_DIRECT_NETWORK)


def refuse_https_proxy(egress: Egress, advice: str = "") -> None:
    """Refuse an `https://` proxy, which container adapters can't use yet (ADR-0021)."""
    if egress.proxy is not None and egress.proxy.scheme == "https":
        raise RunnerError(
            f"the egress profile {egress.profile} uses an https:// proxy, which container "
            "adapters can't use yet: the egress forwarder relays TCP, so a tool checking the "
            f"proxy's certificate would see the forwarder's address instead{advice}"
        )


async def require_forwarder(cli: ContainerCli, forwarder: PinnedImage | None, doing: str) -> None:
    """Refuse a proxied run unless the egress forwarder's image is pinned and present."""
    if forwarder is None:
        raise RunnerError(f"images.lock pins no egress forwarder image, so vante can't {doing}")
    if not await cli.has_image(forwarder.by_digest):
        raise RunnerError(
            "the egress forwarder image isn't present locally; "
            "run `vante tools pull egress-forwarder`"
        )


async def check_egress_path(
    cli: ContainerCli, config: Config, egress: Egress, forwarder: PinnedImage | None
) -> None:
    """Check that a proxied container run under `egress` can reach its proxy.

    Sets up exactly what a proxied run sets up, the isolated egress network, the gateway
    check and the egress forwarder, probes the proxy from the forwarder, and tears it all
    down; no tool container starts. Raises `RunnerError` saying why the path doesn't work,
    with the advice for a loopback proxy on a native Linux daemon. Never sends anything
    direct: the probe only connects to the proxy.
    """
    if egress.proxy is None:
        raise ValueError(f"the egress profile {egress.profile} has no proxy")
    refuse_root()
    refuse_https_proxy(egress)
    await require_forwarder(cli, forwarder, f"check the egress profile {egress.profile}")
    async with open_route(cli, Host.leased(config, _SETUP_DEADLINE), egress, forwarder):
        pass


@contextlib.asynccontextmanager
async def open_route(
    cli: ContainerCli, host: Host, egress: Egress, forwarder: PinnedImage | None
) -> AsyncGenerator[Route]:
    """The run's route out: the bridge for ``direct``; for a proxy profile, an internal
    network and an egress forwarder that are removed when the `async with` ends."""
    if egress.proxy is None:
        yield _DIRECT_ROUTE
        return
    if forwarder is None:
        raise ValueError("a proxied run needs the egress forwarder's image")
    relay = _Forwarder(cli=cli, host=host, egress=egress, image=forwarder)
    try:
        try:
            async with asyncio.timeout(_SETUP_DEADLINE):
                address = await relay.start()
        except TimeoutError:
            raise RunnerError(
                f"setting up the egress network took longer than {_SETUP_DEADLINE:g} s; "
                "the run is refused"
            ) from None
        yield Route(
            network=relay.network,
            dns=_NO_DNS,
            env={"ADAPTER_PROXY": proxy_via(egress, address, _FORWARDER_PORT)},
            redact=egress.redact,
        )
    finally:
        await tear_down(cli, relay.network, [relay.name, host.container])


@dataclass(frozen=True, kw_only=True)
class _Forwarder:
    """One run's egress forwarder and the egress network it is on."""

    cli: ContainerCli
    host: Host
    egress: Egress
    image: PinnedImage

    @property
    def network(self) -> str:
        return f"vante-egress-{self.host.token}"

    @property
    def name(self) -> str:
        return f"vante-forwarder-{self.host.token}"

    async def start(self) -> str:
        """Create the egress network, start the forwarder on it and probe the proxy through it.
        Returns the forwarder's address on the egress network; any failure refuses the run."""
        await _must(
            self.cli,
            [
                "network",
                "create",
                "--internal",
                *_ISOLATED_GATEWAY,
                *self.host.labels,
                self.network,
            ],
            "create the egress network",
        )
        await _refuse_gateway(self.cli, self.network)
        upstream, port = proxy_address(self.egress)
        loopback = is_loopback(upstream)
        native = loopback and await is_native_linux(self.cli, self.host.cli)
        await self._run(_LOOPBACK_ALIAS if loopback else upstream, port, native=native)
        await _must(
            self.cli,
            ["network", "connect", _DIRECT_NETWORK, self.name],
            "connect the egress forwarder",
        )
        address = await self._address()
        probe = await self.cli.call(["exec", self.name, *_FORWARDER_PROBE])
        if probe.exit_status != 0:
            raise RunnerError(_unreachable(self.egress, probe, native=native))
        return address

    async def _run(self, upstream: str, port: int, *, native: bool) -> None:
        """Start the container, relaying to `upstream`. Its address stays out of argv."""
        await _must(
            self.cli,
            [
                "run",
                "-d",
                "--rm",
                "--pull",
                "never",
                "--name",
                self.name,
                *self.host.labels,
                *self.host.hardening(HELPER_RESOURCES, user=self.host.user),
                "--network",
                self.network,
                *(["--add-host", f"{_LOOPBACK_ALIAS}:host-gateway"] if native else []),
                "-e",
                "UPSTREAM_HOST",
                "-e",
                "UPSTREAM_PORT",
                self.image.by_digest,
            ],
            "start the egress forwarder",
            env={"UPSTREAM_HOST": upstream, "UPSTREAM_PORT": str(port)},
        )

    async def _address(self) -> str:
        inspected = await _must(
            self.cli,
            [
                "inspect",
                "--format",
                f'{{{{(index .NetworkSettings.Networks "{self.network}").IPAddress}}}}',
                self.name,
            ],
            "find the egress forwarder's address",
        )
        address = inspected.stdout.strip()
        if not address:
            raise RunnerError(
                "vante couldn't find the egress forwarder's address on the egress network"
            )
        return address


async def _refuse_gateway(cli: ContainerCli, network: str) -> None:
    """Refuse the run unless the egress network has no gateway to the host. A runtime that
    ignores `_ISOLATED_GATEWAY` (before Docker 28) still creates one."""
    inspected = await cli.call(["network", "inspect", "--format", "{{json .IPAM.Config}}", network])
    try:
        if inspected.exit_status != 0:
            raise ValueError(inspected.stderr.strip() or f"exit status {inspected.exit_status}")
        config = json.loads(inspected.stdout)
        if not isinstance(config, list):
            raise TypeError(f"unexpected IPAM config {inspected.stdout.strip()!r}")
        gateways = [entry.get("Gateway") for entry in config if isinstance(entry, dict)]
    except (ValueError, TypeError) as error:
        raise RunnerError(
            f"vante couldn't check the egress network for a gateway: {error}"
        ) from None
    if any(gateways):
        raise RunnerError(
            "the egress network keeps a gateway to the host, so the tool could bypass the egress "
            "forwarder; proxied container runs need a runtime that isolates the gateway "
            "(Docker 28 or later)"
        )


async def _must(
    cli: ContainerCli, args: list[str], doing: str, *, env: Mapping[str, str] | None = None
) -> Completed:
    """Run a setup command; a failure refuses the run, naming what couldn't be done."""
    done = await cli.call(args, env=env)
    if done.exit_status != 0:
        message = f"vante couldn't {doing} (exit status {done.exit_status})"
        tail = done.stderr.strip().splitlines()[-STDERR_TAIL_LINES:]
        if tail:
            message += f":\n{indented(tail)}"
        raise RunnerError(message)
    return done


def _unreachable(egress: Egress, probe: Completed, *, native: bool) -> str:
    reason = probe.reason
    message = (
        f"the egress profile {egress.profile} can't reach its proxy {shown_proxy(egress)} "
        f"from the egress forwarder ({egress.redact(reason)}); the run is refused rather "
        "than sent direct"
    )
    if native:
        message += (
            ". With a native Linux Docker daemon, containers reach the host at the Docker "
            "bridge's address, so a proxy listening only on 127.0.0.1 can't be reached: bind "
            "it on the bridge too, for example `SocksPort 172.17.0.1:9050` for Tor"
        )
    return message
