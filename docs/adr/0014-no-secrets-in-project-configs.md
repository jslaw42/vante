# Secrets are refused in project and investigation configs

API keys and LLM credentials may only come from the global config, `VANTE_*` environment variables or the OS keychain. vante refuses to load secrets from a project's or investigation's `vante.toml`. Projects are meant to be zipped and handed over, so a key that ends up in the project directory is a leak waiting to happen.

## Amendment (2026-12-16): the refusal is structural

The refusal doesn't rely on spotting secret-looking keys. Secret fields are typed as secrets and exist only in the global config model, and every config model forbids unknown keys. A secret in a project or investigation `vante.toml` is therefore a key that layer doesn't have, and loading fails loudly, naming the file and the key. URL-valued settings are the one place a secret could hide inside an allowed key, so URLs outside the global config refuse embedded credentials (`https://user:pass@…`).

## Amendment (2026-12-17): configured secrets are redacted before anything is stored

A key can still reach the project when a tool or API echoes it back, in a URL, an error message or a log line. So every secret in the effective config, keys resolved from the keychain included, is replaced with `[REDACTED:<config key>]` before anything is stored: evidence, artifacts, logs and checkpoints, and the error messages shown to the analyst or an agent. At start, vante resolves every provider key and every key a registered adapter requires, keychain included, so a key held only in the keychain is redacted even from a command that never uses it, such as an investigation's purpose. Values shorter than 8 characters aren't redacted, since replacing them would mangle ordinary text. Containers get secrets only as `-e NAME` (ADR-0020).

## Amendment (2026-12-17): where adapter keys live

An adapter's manifest names the keys it requires (`required_keys`). Each is a secret field of the global config's `[keys]` table, `[keys] <name> = "…"`, and so also `VANTE_KEYS__<NAME>`; the OS keychain holds it under service `vante`, account `keys.<name>`, the config key path, as with `providers.<provider>.api_key` (ADR-0025). Config and `VANTE_*` win over the keychain. `vante doctor` reports an adapter whose required key none of them has as unable to run.

## Amendment (2026-12-17): redaction applies to binary artifacts too

Redaction replaces a secret's UTF-8 bytes in every artifact, not only in those that decode as text. A key echoed into a binary capture, say a PDF or a zip, would otherwise be stored as is. The placeholder isn't the secret's length, so this can break formats that record byte offsets, such as a PDF's cross-reference table or a zip's central directory. We accept that: an artifact that no longer opens is recoverable by running the adapter again, while a stored key is a leak. Artifacts are addressed by the hash of their redacted bytes.
