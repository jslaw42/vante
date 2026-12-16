# Secrets are refused in project and investigation configs

API keys and LLM credentials may only come from the global config, `VANTE_*` environment variables or the OS keychain. vante refuses to load secrets from a project's or investigation's `vante.toml`. Projects are meant to be zipped and handed over, so a key that ends up in the project directory is a leak waiting to happen.

## Amendment (2026-12-16): the refusal is structural

The refusal doesn't rely on spotting secret-looking keys. Secret fields are typed as secrets and exist only in the global config model, and every config model forbids unknown keys. A secret in a project or investigation `vante.toml` is therefore a key that layer doesn't have, and loading fails loudly, naming the file and the key. URL-valued settings are the one place a secret could hide inside an allowed key, so URLs outside the global config refuse embedded credentials (`https://user:pass@…`).
