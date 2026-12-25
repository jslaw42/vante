"""A global config with a `gateway` or a `local` provider for the LLM seam, or with its egress
through a proxy."""

from pathlib import Path

from config_support import global_config

from vante.config import Config, load_config

GATEWAY_URL = "https://gateway.example/api/v1"
GATEWAY = f'[providers.gateway]\nbase_url = "{GATEWAY_URL}"\n'
LOCAL = '[providers.local]\nbase_url = "http://localhost:11434/v1"\nauth = false\n'
LEAD = '[models]\nlead = "gateway:big-model"\n'
GATEWAY_KEY = "sk-gw-vante-own-key"
TOR = '[llm]\negress = "tor"\n[egress.profiles.tor]\nurl = "socks5h://analyst:pr0xy-pa55@127.0.0.1:9050"\n'


def llm_config(
    tmp_path: Path,
    global_toml: str = GATEWAY + LEAD,
    *,
    key: str | None = GATEWAY_KEY,
    project_toml: str = "",
    investigation_toml: str = "",
) -> Config:
    xdg = tmp_path / "xdg"
    global_config(tmp_path, global_toml)
    project_dir: Path | None = None
    if project_toml:
        project_dir = tmp_path / "project"
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "vante.toml").write_text(project_toml)
    investigation_dir: Path | None = None
    if investigation_toml:
        investigation_dir = tmp_path / "project" / "investigations" / "acme"
        investigation_dir.mkdir(parents=True, exist_ok=True)
        (investigation_dir / "vante.toml").write_text(investigation_toml)
    full_env = {"XDG_CONFIG_HOME": str(xdg)}
    if key is not None:
        full_env.setdefault("VANTE_PROVIDERS__GATEWAY__API_KEY", key)
    return load_config(project_dir=project_dir, investigation_dir=investigation_dir, env=full_env)


def local_config(tmp_path: Path, extra: str = "") -> Config:
    return llm_config(tmp_path, LOCAL + '[models]\nlead = "local:qwen3:32b"\n' + extra, key=None)
