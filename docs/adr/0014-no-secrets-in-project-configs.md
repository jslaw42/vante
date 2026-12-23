# Secrets are refused in project and investigation configs

API keys and LLM credentials may only come from the global config, `VANTE_*` environment variables or the OS keychain. vante refuses to load secrets from a project's or investigation's `vante.toml`. Projects are meant to be zipped and handed over, so a key that ends up in the project directory is a leak waiting to happen.

## Amendment (2026-12-16): the refusal is structural

The refusal doesn't rely on spotting secret-looking keys. Secret fields are typed as secrets and exist only in the global config model, and every config model forbids unknown keys. A secret in a project or investigation `vante.toml` is therefore a key that layer doesn't have, and loading fails loudly, naming the file and the key. URL-valued settings are the one place a secret could hide inside an allowed key, so URLs outside the global config refuse embedded credentials (`https://user:pass@…`).

## Amendment (2026-12-17): configured secrets are redacted before anything is stored

A key can still reach the project when a tool or API echoes it back, in a URL, an error message or a log line. So every secret in the effective config, keys resolved from the keychain included, is replaced with `[REDACTED:<config key>]` before anything is stored or shown: evidence, artifacts and logs, and the error messages shown to the analyst. LangGraph checkpoints are redacted the same way before they reach `checkpoints.db`, and the text handed to an agent will follow once the agent runtime exists. Values shorter than 8 characters aren't redacted, since replacing them would mangle ordinary text. Containers get secrets only as `-e NAME` (ADR-0020).

## Amendment (2026-12-17): where adapter keys live

An adapter's manifest names the keys it requires (`required_keys`). Each is a secret field of the global config's `[keys]` table, `[keys] <name> = "…"`, and so also `VANTE_KEYS__<NAME>`; the OS keychain holds it under service `vante`, account `keys.<name>`, the config key path. (A provider key's keychain entry is bound to the provider's alias and endpoint instead; ADR-0028.) Config and `VANTE_*` win over the keychain. `vante doctor` reports an adapter whose required key none of them has as unable to run.

## Amendment (2026-12-17): redaction applies to binary artifacts too

Redaction replaces a secret's UTF-8 bytes in every artifact, not only in those that decode as text. A key echoed into a binary capture, say a PDF or a zip, would otherwise be stored as is. The placeholder isn't the secret's length, so this can break formats that record byte offsets, such as a PDF's cross-reference table or a zip's central directory. We accept that: an artifact that no longer opens is recoverable by running the adapter again, while a stored key is a leak. Artifacts are addressed by the hash of their redacted bytes.

## Amendment (2026-12-18): every command reads the keychain at start

Redaction can only replace a key it knows. A key held only in the OS keychain is otherwise known once something uses it, yet any command may echo it before then: an investigation's purpose or a claim note can quote a key no adapter run has resolved. So every command except `vante --help` and `vante --version` reads the keychain at start, a subcommand's `--help` included: once for each configured provider with authentication on whose key the global config and `VANTE_*` don't set (ADR-0028), and once for each key an adapter vante knows requires. That includes read-only commands such as `vante ls`.

The cost is a keychain read per key on every run. On macOS a keychain item's access list names the Python binary that stored it, so after a Python upgrade, `vante ls` can raise a keychain prompt where before only a command that used the key would. We accept that, since a prompt is visible and a stored key is a leak.

A global config or `VANTE_*` variable that fails validation doesn't stop this, and doesn't stop a command that doesn't need it, such as `vante init` or `vante ls`; a command that loads the config reports what is wrong. vante registers the secrets it can find in the unvalidated config instead: the value at each secret-typed key, as text even if TOML reads it as a number, the password of each URL, and the keychain's keys. A global config that isn't valid TOML has no values to register, so its secrets aren't redacted until it parses.

## Amendment (2026-12-22): errors go to a log outside the project

An unexpected error that vante only shows as a message is also written with its traceback to the error log, `$XDG_STATE_HOME/vante/vante.log`. A traceback can quote case data and local paths, so the log belongs to the analyst's machine and not to the project, which is meant to be handed over. It is redacted like everything else, only its owner can read it, and its size is bounded. Nothing sends it anywhere (ADR-0010). vante logs the error itself and never adds prompts, replies or tool results. Libraries' errors go there too, but not their warnings, which can quote what they were working on.

## Amendment (2026-12-22): the store redacts in one layer

Every write goes through `Transaction`, which redacts the text it is given before any other store code sees it. The modules below it hold no redactor, so there is one place to check, and a test puts a secret into every text field of every write operation. An investigation given to a write isn't redacted, since its name is only looked up. A claim read back to be compared or confirmed is redacted by the same layer, because it may be older than a secret configured since. Other data from before then stays as it is, also where a merge moves it. Artifacts are redacted as their bytes are written. Text that is only ever matched as a whole is refused when it holds a secret, since two keys could become the same placeholder: an investigation's name, a registry identifier, and the keys of proposals and analyst messages.

## Amendment (2026-12-23): escaped and shortened secrets are redacted too

An error message often quotes a value with `repr`, and a tool's output may hold it as JSON. Both escape backslashes, quotes, control characters and some others, so the secret no longer appears as configured. Redaction therefore matches each character of a secret as it is, percent-encoded, or escaped as Python's `repr` (of text or of its UTF-8 bytes) or JSON writes it, once or twice over, as in the `repr` of a `repr`. That holds for text, bytes and streams. A secret of only letters, digits and `_.-~` looks the same escaped, so this adds nothing for it.

A secret of at least 16 characters is also matched when it is shortened in the middle, as `reprlib` and pydantic do: its first and last 8 characters must show, with `...` or `…` between them on the same line. More of the secret may show beside the ellipsis, up to 24 characters on each side. What stands there isn't compared with the secret, since an escape may be cut in half, and the whole shortened form is replaced.

A backslash directly before a secret that starts with a quote or slash, or beside one that itself starts or ends with a backslash, can't be told apart from an escape, so it may be replaced with the secret.

Some forms aren't redacted, since matching them would mangle ordinary text or can't be done reliably:

- a secret cut off at one end, or shortened so that fewer than 8 characters show at either end, including the masked keys some services print
- a shortened secret under 16 characters, or slightly longer if its eighth character is a backslash
- a shortened secret that shows more than 24 further characters on one side
- a secret split into pieces with other text between them, such as line breaks from wrapping or the adjacent string literals `pprint` writes
- a secret escaped more than twice, percent-encoded more than once, or escaped and then percent-encoded
- a backslash written as a hex escape such as `\u005c`, which neither `repr` nor Python's `json` does
- other encodings, such as Base64, HTML entities or a shell's quoting
