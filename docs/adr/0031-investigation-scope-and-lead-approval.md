# Investigation scope bounds lead approval

This amends ADR-0023 and preserves the explicit per-investigation choice in ADR-0001.

**Investigation scope** determines which collection is permitted. Every investigation starts passive unless the analyst explicitly enables active scope for that investigation. Project defaults, agents and policy changes cannot grant this permission. Classify a lead by the full specialist allowlist, including temporarily unavailable adapters.

**Auto-approval** applies to new proposals within that scope. `off` (default) leaves every proposal for review. `passive` approves passive leads only. `on` approves all permitted leads. A project or investigation can set the policy. A session override is audited, expires on exit and leaves the existing backlog unchanged. Provider approvals and claim decisions stay separate.

Enforce the restriction for manual and automatic work alike. Recheck current permissions and capabilities before dispatch, including on resume. If a specialist's scope has widened since approval, hold the lead for fresh review even when the investigation permits the wider scope. Explain the block without running the adapter. An approval can outlive a session or a change to the specialist.

## Considered Options

- A single switch could let an inherited approval policy silently widen the investigation.
- Reapplying policy changes to existing leads could start an entire backlog unexpectedly.

## Amendment (2026-12-20) — Scope per adapter and subject; LLM-proposed leads

[ADR-0033](0033-scope-per-adapter-and-subject.md) decides scope per adapter and subject: in an investigation without active scope, active pairs are left off a lead's effective allowlist instead of making the whole lead out of scope. [ADR-0034](0034-untrusted-text-and-llm-proposed-leads.md) limits the auto-approve policy to blackboard proposals: leads an LLM proposes always wait for the analyst.
