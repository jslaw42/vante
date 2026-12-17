"""Which egress an adapter run takes, and how evidence names it (ADR-0021)."""

from pathlib import Path

import pytest

from vante.config import load_config
from vante.egress import Egress, resolve_egress

PROFILES = (
    "".join(
        f'[egress.profiles.{name}]\nurl = "socks5h://127.0.0.1:{port}"\n'
        for name, port in [
            ("glob", 9001),
            ("proj", 9002),
            ("inv", 9003),
            ("env", 9004),
            ("cli", 9005),
        ]
    )
    + '[egress.profiles.pin]\nurl = "http://proxy.example:3128"\n'
)


def egress_for(
    tmp_path: Path,
    adapter: str = "dns",
    *,
    global_selects: str | None = None,
    project: str = "",
    investigation_selects: str | None = None,
    env_selects: str | None = None,
    cli_selects: str | None = None,
) -> Egress:
    """The egress of a run of `adapter` with each layer selecting the profile it's given."""
    selects = "" if global_selects is None else f'[egress]\nprofile = "{global_selects}"\n'
    files = {
        tmp_path / "xdg" / "vante" / "config.toml": selects + PROFILES,
        tmp_path / "project" / "vante.toml": project,
        tmp_path / "inv" / "vante.toml": (
            ""
            if investigation_selects is None
            else f'[egress]\nprofile = "{investigation_selects}"\n'
        ),
    }
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    if env_selects is not None:
        env["VANTE_EGRESS__PROFILE"] = env_selects
    config = load_config(
        project_dir=tmp_path / "project",
        investigation_dir=tmp_path / "inv",
        env=env,
        overrides={"egress.profile": cli_selects},
    )
    return resolve_egress(config, adapter)


def test_with_no_selection_a_run_goes_direct(tmp_path: Path) -> None:
    egress = egress_for(tmp_path)

    assert egress == Egress(profile="direct")
    assert egress.label == "direct"


@pytest.mark.parametrize(
    ("layers", "expected"),
    [
        ({"global_selects": "glob"}, "glob"),
        ({"global_selects": "glob", "project": '[egress]\nprofile = "proj"\n'}, "proj"),
        (
            {
                "global_selects": "glob",
                "project": '[egress]\nprofile = "proj"\n',
                "investigation_selects": "inv",
            },
            "inv",
        ),
        ({"global_selects": "glob", "investigation_selects": "direct"}, "direct"),
    ],
)
def test_a_later_config_layers_selection_wins(
    tmp_path: Path, layers: dict[str, str], expected: str
) -> None:
    assert egress_for(tmp_path, **layers).profile == expected


def test_the_projects_pin_for_an_adapter_wins_over_every_layers_selection(
    tmp_path: Path,
) -> None:
    egress = egress_for(
        tmp_path,
        global_selects="glob",
        project='[egress]\nprofile = "proj"\n[egress.adapters]\ndns = "pin"\n',
        investigation_selects="inv",
        env_selects="env",
        cli_selects="cli",
    )

    assert egress.profile == "pin"
    assert egress.label == "pin (http)"


def test_a_pin_to_direct_wins_over_a_selected_proxy(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path, project='[egress.adapters]\ndns = "direct"\n', investigation_selects="inv"
    )

    assert egress == Egress(profile="direct")


def test_a_pin_for_another_adapter_does_not_apply(tmp_path: Path) -> None:
    egress = egress_for(
        tmp_path, project='[egress.adapters]\nwhois = "pin"\n', investigation_selects="inv"
    )

    assert egress.profile == "inv"
    assert egress.label == "inv (socks5h)"
