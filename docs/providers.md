# Connecting an LLM provider

vante's agents run on any endpoint that speaks the OpenAI Chat Completions protocol: a gateway such as OpenRouter or Vercel AI Gateway, OpenAI itself, a local inference server such as Ollama or LM Studio, or your organization's own server. vante calls that endpoint directly and leaves any routing behind it to the endpoint. It ships no default provider or model, so you choose both.

You configure each endpoint once, as a named **provider**, in your global config (`~/.config/vante/config.toml`, or `$XDG_CONFIG_HOME/vante/config.toml`) or in `VANTE_*` variables. You then pick models with `provider:model` references. One provider and one `lead` model are enough to start: the specialists and the report agent use the `lead` model unless you give them their own.

Commands that run no LLM, such as `vante ls` and `vante export`, work without any of this.

## Quick start

`vante setup` asks for one provider: an alias, the API base URL, whether it needs a key, the key if it does, and the model ID to use as `lead`. It stores the key in your OS keychain and can check the connection if you ask. You can run it before your server is up: setup saves the provider even if the check fails. If the endpoint refuses the key, setup asks whether to keep it anyway (default no).

To check the configuration later, run `vante doctor`. It sends nothing over the network. `vante doctor --test-llm` also sends one GET to each provider's `/models` resource to check that the endpoint is reachable and accepts your key. It never sends a prompt, and a successful check doesn't prove that a model exists or supports tool calling.

`vante providers list` shows your configured providers, without keys.

## How a provider is configured

```toml
[providers.<alias>]
base_url = "https://…/v1"   # the API base URL, including its full path prefix
auth = true                 # send a Bearer key (default true)
streaming = true            # stream responses (default true)
allow_insecure = false      # allow plain HTTP to a non-loopback host (default false)
# api_key = "…"             # better kept in the keychain or a VANTE_* variable

[models]
lead = "<alias>:<model-id>"
# specialist = "<alias>:<model-id>"   # defaults to lead
# report = "<alias>:<model-id>"       # defaults to lead
```

- **Alias**: starts with a lowercase letter and uses lowercase letters, digits and single underscores (`openrouter`, `work_gateway`, `lmstudio`). Double underscores are reserved for `VANTE_*` variable nesting.
- **`base_url`**: the URL that `/chat/completions` and `/models` are appended to, for example `https://openrouter.ai/api/v1`. Give the full prefix your server uses, even a nested one such as `https://llm.example.com/inference/openai/v1`. It may not contain a username or password, a query string or a fragment. vante never follows redirects, so use the final URL.
- **Model reference**: vante splits `provider:model` at the first colon and passes the rest to the endpoint unchanged, so IDs with slashes or further colons work: `openrouter:anthropic/claude-sonnet-4.5`, `ollama:qwen3:32b`. Copy the exact ID from your provider's model list. The model IDs below are examples.
- **`streaming = false`**: for servers that can only return complete responses.

The lead agent and specialists need a model with native tool calling; vante doesn't emulate tool calls. A malformed tool call is never run: the model gets one chance to correct it, and a second invalid reply in a row fails the turn.

### Keys

With `auth = true`, vante looks for the provider's key in this order:

1. `VANTE_PROVIDERS__<ALIAS>__API_KEY`, for example `VANTE_PROVIDERS__OPENROUTER__API_KEY`
2. `api_key` under `[providers.<alias>]` in the global config
3. the OS keychain, where `vante setup` stores it

A keychain entry belongs to the alias *and* the endpoint. If you change a provider's `base_url`, vante won't send the old key to the new server; store a key for the new endpoint. `OPENAI_API_KEY`, `OPENAI_BASE_URL` and other OpenAI SDK variables have no effect on vante.

With `auth = false`, vante sends no `Authorization` header at all, and a configured key is an error. Use it for local servers that need no key; you don't need a dummy key.

Keys never go in a project's or investigation's `vante.toml`: vante refuses to load them there.

### Environment-only configuration

Every setting has a `VANTE_*` form, so vante can run without a config file:

```sh
export VANTE_PROVIDERS__OLLAMA__BASE_URL=http://localhost:11434/v1
export VANTE_PROVIDERS__OLLAMA__AUTH=false
export VANTE_MODELS__LEAD=ollama:qwen3:32b
```

## Where your data goes

Every request carries the investigation's evidence, notes and conversation. Whoever runs the endpoint can read it, and so can whoever the endpoint forwards it to.

- **Gateways** such as OpenRouter and Vercel AI Gateway pass your requests on to the model's provider, and may choose among several. Their data-retention and training policies, and those of the providers they route to, apply. vante can't see or control that routing, so check your gateway's settings.
- **OpenAI** and other hosted APIs see everything you send under their own data policies.
- **A local provider**, one at `localhost` or a loopback IP such as `127.0.0.1` or `::1`, keeps your data on your machine. vante reaches it directly, past any proxy, and allows plain HTTP.
- **Everything else is remote**, a server on your LAN or VPN included. vante requires HTTPS unless the provider sets `allow_insecure = true`, and routes remote requests through your global `llm.egress` profile (`direct` by default; a proxy profile fails closed). Some hosted providers block Tor exits.

When a session starts, vante shows each model, the roles and specialist definitions that use it and how its requests travel (on this machine, or remote through `llm.egress`), marks a provider that still needs approval, and warns when local and remote providers are mixed. `/status` adds each model's endpoint and whether its provider is trusted, approved or needs approval.

### Certificates through a proxy

When `llm.egress` is a proxy profile, vante checks the endpoint's certificate itself, against the public CAs in certifi's bundle. If the operating system did the check, macOS could download a missing intermediate certificate directly, past the proxy, and expose your address.

The cost is that vante refuses an endpoint whose CA is installed only in your operating system, such as a company's internal CA, and one that leaves out an intermediate certificate. You can:

- have the endpoint send its full certificate chain, from a public CA, or
- set `llm.egress = "direct"` in the global config, if the endpoint may see your address. Without a proxy, the operating system does the check and a CA installed there works.

## Using different models per role

```toml
[models]
lead = "openrouter:anthropic/claude-sonnet-4.5"
specialist = "ollama:qwen3:32b"
```

A project or investigation `vante.toml` can override `[models]` too, but only with aliases from your own global config. A teammate's project can say `lead = "work_gateway:…"`; it works for you only if you have defined `work_gateway` yourself, with your own key.

A role you set explicitly keeps its model when `lead` changes. A specialist definition's own `model` beats its role.

## Thinking

```toml
[thinking]
lead = "medium"      # "off" (default), "low", "medium" or "high"
specialist = "low"
```

Any config layer can set `[thinking]` per role, as can `VANTE_THINKING__LEAD`. A level other than `off` adds `reasoning_effort` to each request, and vante shows reasoning text in the session when the endpoint returns it in a `reasoning_content` or `reasoning` field. Both are extensions to the OpenAI API, so support depends on the endpoint and the model: some honour the effort, some ignore it, and some reject the request, so set the role back to `off` if requests start failing. Many models return no reasoning text at all. With `off`, vante sends no reasoning setting and discards any reasoning it receives.

Reasoning is redacted like everything else vante shows, never sent back to the provider and never stored. See [the design](design.md#thinking).

## Approving providers for a project

The providers your global `[models]` defaults select are trusted: you chose them for every project. Defining another provider doesn't trust it. When a project override, an investigation override or a specialist definition would first send a request to a different provider, vante stops and shows where the setting comes from, the alias, the endpoint and the model, and asks before it sends anything, conversation history included.

- **Deny**, and only the operation that needed that provider is blocked: a chat turn or report turn is skipped (pending reports wait for later), and a lead whose specialist needed it fails and can be approved again. The session goes on, and it doesn't ask about that provider again; `vante providers approve <name>` in another terminal still takes effect.
- **Approve**, and vante remembers it for this project and endpoint. Changing the model on that endpoint doesn't ask again.
- **Unattended work**, with no one to ask, fails closed and names the `vante providers approve` command to run. The auto-approve policy and setup's `--yes` never approve a provider.

```sh
vante providers approvals          # approvals for the current project
vante providers approve <name>     # approve a provider ahead of time, e.g. for unattended work
vante providers revoke <name>      # withdraw an approval
```

Approvals are stored on your machine, outside the project, in `$XDG_STATE_HOME/vante/approvals.json` (by default `~/.local/state/vante/approvals.json`), keyed by the project's resolved path, the provider alias and its endpoint. Moving the project or changing the provider's `base_url` asks again; `vante providers approvals` marks an approval whose provider now points elsewhere. A project you hand over carries no approvals. One limitation: a *different* project later created at the same path inherits the old approvals, so revoke them when you delete a project you won't recreate.

Configuration changes take effect in the next session; a running session keeps the providers it opened with. When you resume with a different lead model, or the same one whose provider now points at another `base_url`, vante tells you before it sends anything, asks for approval before sending the conversation to a new endpoint and keeps the history. If the new model rejects the conversation, vante reports it, keeps the conversation and suggests setting `[models] lead` back to the model that held it.

## Example configurations

### OpenRouter

```toml
[providers.openrouter]
base_url = "https://openrouter.ai/api/v1"

[models]
lead = "openrouter:anthropic/claude-sonnet-4.5"
```

Key: an OpenRouter API key, via `vante setup` or `VANTE_PROVIDERS__OPENROUTER__API_KEY`. OpenRouter decides which upstream provider serves each request; its privacy settings control whether providers that log or train on prompts can be used.

### Vercel AI Gateway

```toml
[providers.vercel]
base_url = "https://ai-gateway.vercel.sh/v1"

[models]
lead = "vercel:anthropic/claude-sonnet-4.5"
```

Key: an AI Gateway API key, via `vante setup` or `VANTE_PROVIDERS__VERCEL__API_KEY`. Model IDs take the form `<creator>/<model>`. The gateway forwards requests to the model's provider under the gateway's and that provider's data policies.

### OpenAI

```toml
[providers.openai]
base_url = "https://api.openai.com/v1"

[models]
lead = "openai:gpt-5"
```

Key: an OpenAI API key, via `vante setup` or `VANTE_PROVIDERS__OPENAI__API_KEY`. `OPENAI_API_KEY` is ignored. vante uses the Chat Completions API, not the Responses API.

### Ollama

```toml
[providers.ollama]
base_url = "http://localhost:11434/v1"
auth = false

[models]
lead = "ollama:qwen3:32b"
```

No key. Pull a model with tool support first (`ollama pull qwen3:32b`). Requests stay on your machine. If Ollama runs on another machine, it is a remote provider: put it behind HTTPS, or set `allow_insecure = true` and accept that prompts cross the network in plain text.

### LM Studio

```toml
[providers.lmstudio]
base_url = "http://localhost:1234/v1"
auth = false

[models]
lead = "lmstudio:qwen/qwen3-32b"
```

No key. Start LM Studio's local server and load a model with tool support; use the model ID the server lists. Requests stay on your machine.

### A self-hosted endpoint

```toml
[providers.work_gateway]
base_url = "https://llm.example.internal/inference/openai/v1"
# streaming = false        # if the server can't stream
# allow_insecure = true    # only for plain HTTP on a network you trust

[models]
lead = "work_gateway:my-org/model-id"
```

Key: whatever Bearer token your server expects, via `vante setup`, `VANTE_PROVIDERS__WORK_GATEWAY__API_KEY` or `api_key` in the global config; set `auth = false` if it needs none. A server on a private network is remote: vante needs HTTPS for it unless you set `allow_insecure = true`, and sends its requests through `llm.egress`. Your organization's logging and retention policies apply.

## See also

- [Design §4, Models and providers](design.md#models-and-providers-adr-0025-adr-0028)
- [ADR-0028](adr/0028-openai-compatible-providers-trust-and-loopback.md): why providers, approvals and the loopback exception work this way
- [ADR-0014](adr/0014-no-secrets-in-project-configs.md): where secrets may live
