# LLM provider access: vante's own keys, a pinned client and a separate egress

**Models per role.** The global config names a model per role, `[models] lead`, `specialist` and `report`, as `provider:model` strings. The project and investigation configs may override them, and a specialist definition's `model` overrides its role's default. Only `langchain-anthropic` is a dependency for now; other providers come later as optional extras. Every model is built by one factory, so no other code constructs a chat model.

**Keys come only from vante's secret sources** (ADR-0014): a `VANTE_*` variable, then the global config, then the OS keychain through `keyring`. `vante setup` stores the key in the keychain. vante hands the client its key and base URL explicitly and pins anything else the provider SDK would read from the environment, so `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` and the SDK's own proxy variables have no effect. `vante setup` and `vante doctor` say so when such a variable is set, so its being ignored isn't a surprise. On a Linux machine without a Secret Service, setup tells the analyst to set the `VANTE_*` variable instead and writes the key nowhere.

**LLM calls have their own egress.** They don't follow the investigation's egress profile (ADR-0021). The global-only `llm.egress` names the profile they use, `direct` by default, under ADR-0021's rules: a proxy profile fails closed, `socks5h` is required, and `HTTP(S)_PROXY` in the environment is refused under `direct`. Adapter egress protects the subject from noticing the investigation; the LLM provider is a party the analyst chose and gives the content to anyway, and providers often block Tor exits.

**Usage is recorded from the start.** Every LLM call's model, input and output tokens, role and lead go into the store. Nothing enforces budgets until M4, but spend history can't be recovered later.

## Considered Options

- Routing LLM calls through the investigation's egress: providers often refuse Tor exits, and the provider sees the content whatever route it takes.
- Honouring `ANTHROPIC_API_KEY`: a fourth secret source outside ADR-0014, and a key the analyst set for another tool would silently be spent on investigations.
- A provider-neutral client such as LiteLLM: another layer next to LangChain's chat-model integrations, which LangGraph already uses (ADR-0005).

## Amendment (2026-12-17): what the roles are for

`lead` is the lead agent's model, for chat turns, report turns and regenerating the brief alike, so one conversation runs on one model. `specialist` is the specialists' default. `report` belongs to the report agent that writes Markdown reports from the store (`/report`, M5); nothing uses it before then, so M3 records usage for `lead` and `specialist` only.

## Superseded in part (2026-12-19)

ADR-0028 replaces Anthropic with any OpenAI Chat Completions endpoint configured as a named provider, binds keychain keys to the provider's alias and endpoint, adds approval for providers that only an override selects, and lets loopback endpoints bypass `llm.egress`. The secret sources, the pinned client, the separate egress for remote endpoints, usage recording and the roles above still hold.

## Superseded in part (2026-12-20)

Financial provisions superseded by [ADR-0030](0030-token-usage-and-external-billing.md).
