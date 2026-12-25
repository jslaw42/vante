"""Write the config file of a layer, and load it."""

from pathlib import Path

from vante.config import Config, load_config


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def global_config_file(env: dict[str, str]) -> Path:
    return Path(env["XDG_CONFIG_HOME"]) / "vante" / "config.toml"


def layer_file(env: dict[str, str], tmp_path: Path, layer: str) -> Path:
    return global_config_file(env) if layer == "global" else tmp_path / layer / "vante.toml"


def load_with(env: dict[str, str], config_toml: Path, layer: str) -> Config:
    """Load the config with `config_toml` as the global, project or investigation config."""
    return load_config(
        project_dir=config_toml.parent if layer == "project" else None,
        investigation_dir=config_toml.parent if layer == "investigation" else None,
        env=env,
    )
