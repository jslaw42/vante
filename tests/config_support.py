"""Write the config files a test's commands and runs read."""

from pathlib import Path


def global_config(tmp_path: Path, text: str) -> None:
    """Write the global config of a test that runs in `clean_environment`."""
    config = tmp_path / "xdg" / "vante" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")
