"""Whether each adapter can run, from what the other checks found."""

from collections.abc import Mapping
from dataclasses import dataclass

from vante.adapters.registry import ContainerAdapter, RegisteredAdapter
from vante.config import Config
from vante.doctor._checks import Check, Status
from vante.doctor._egress import Profile
from vante.doctor._runtime import Runtime
from vante.egress import Egress, EgressError, refuse_unproxyable
from vante.keys import KEYRING_SERVICE, adapter_key, keyring_account


@dataclass(frozen=True, kw_only=True)
class AdapterChecks:
    """Decides whether an adapter can run from what the other checks found."""

    config: Config
    runtime: Runtime
    present: Mapping[str, bool]
    mount: Check
    profiles: Mapping[str, Profile]

    def check(self, adapter: RegisteredAdapter, egress: Egress) -> Check:
        """Whether `adapter` can run under `egress`, and if not, every reason why not."""
        reasons = []
        if isinstance(adapter, ContainerAdapter):
            reasons += self._container(adapter)
            required = adapter.manifest_file.required_keys
        else:
            if (refusal := adapter.config_refusal(self.config)) is not None:
                # A warning: an analyst who never set an adapter up isn't missing anything else.
                return Check(
                    name=adapter.name, status=Status.WARNING, detail=f"can't run: {refusal}"
                )
            required = adapter.manifest.required_keys
        if egress.network:
            reasons += self._egress(adapter, egress)
        reasons += [
            _missing_key(key) for key in sorted(required) if adapter_key(key, self.config) is None
        ]
        pin = self.config.egress.adapters.get(adapter.name)
        if not egress.network:  # no profile or pin concerns it
            route = " without network"
        else:
            route = "" if pin is None else f", pinned to {pin}"
        if not reasons:
            return Check(name=adapter.name, status=Status.OK, detail=f"can run{route}")
        return Check(
            name=adapter.name,
            status=Status.FAILED,
            detail=f"can't run{route}: {'; '.join(reasons)}",
        )

    def _egress(self, adapter: RegisteredAdapter, egress: Egress) -> list[str]:
        """Why `adapter` can't use `egress`, a profile it sends traffic through."""
        reasons = []
        profile = self.profiles[egress.profile]
        if adapter.manifest is not None:
            try:
                refuse_unproxyable(egress, adapter.name, proxy=adapter.manifest.proxy)
            except EgressError as error:
                reasons.append(str(error))
        if profile.host_error is not None:
            reasons.append(f"its egress profile {profile.name} can't be used (see Egress profiles)")
        elif isinstance(adapter, ContainerAdapter) and profile.container_error is not None:
            reasons.append(
                f"its egress profile {profile.name} can't be used from a container "
                "(see Egress profiles)"
            )
        return reasons

    def _container(self, adapter: ContainerAdapter) -> list[str]:
        if adapter.manifest is None:
            return ["images.lock pins no image for it"]
        if not self.runtime.usable:
            return [f"the container CLI {self.runtime.binary} isn't usable"]
        reasons = []
        if not self.present[adapter.name]:
            reasons.append(f"its image isn't pulled; run `vante tools pull {adapter.name}`")
        if self.mount.status is Status.FAILED:
            reasons.append("the project mount check failed (see Project)")
        return reasons


def _missing_key(name: str) -> str:
    return (
        f"it needs the {name} key; set [keys] {name} in the global config or "
        f"VANTE_KEYS__{name.upper()}, or store it in the OS keychain (service {KEYRING_SERVICE}, "
        f"account {keyring_account(name)})"
    )
