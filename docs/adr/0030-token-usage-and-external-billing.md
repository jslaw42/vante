# Record token usage and leave billing to external services

This supersedes [ADR-0026](0026-reserve-before-billable-work.md) and the financial parts of ADRs 0007, 0022, 0023 and 0025.

A configured model ID may name a gateway route. The endpoint can change the upstream model, apply caching or negotiate rates that vante cannot observe. A local price table would give analysts an unreliable basis for authorising spending. Analysts manage charges and limits with their gateways, providers and paid API services. A gateway cannot limit charges incurred independently by an adapter.

Keep local usage records across sessions. Record the configured model, endpoint, reported model when available, role, investigation, optional lead and reported input and output tokens. Missing counts remain unknown. Show partial totals explicitly. Reading usage requires neither a provider connection nor an LLM.

Remove offline pricing, price overrides, lead estimates, monetary accounting, reservations, spending limits and cost-based approval. Keep the existing step, depth and concurrency limits. A provider refusal follows normal error handling. There is no local balance to raise or reconcile.

## Considered Options

- Maintaining per-model prices would require assumptions about routing and billing.
- Cumulative token caps would introduce a second limit that could fail when endpoints omit usage.
- Discarding usage would make it harder to diagnose long conversations and compare models.
