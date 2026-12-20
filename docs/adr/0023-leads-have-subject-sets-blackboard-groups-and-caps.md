# Leads have subject sets; the blackboard groups and caps its proposals

This amends ADR-0007, whose leads had a single subject entity and could name an adapter instead of a specialist. A lead now always names a specialist, since only specialists are started by the lead dispatcher (ADR-0022).

One subfinder run can return hundreds of hosts. If every new Domain proposed its own infra-mapper lead, one run would flood the backlog, and under an auto-approve policy it would start hundreds of LLM runs. So a lead has **one or more subject entities**, all of types its specialist accepts. After an ingest, the blackboard collects the **new** entities of one adapter run (or one batch of seeds) and proposes **one lead per specialist** that accepts any of them. Merging evidence into an entity that already existed proposes nothing. Adapters already take batches (ADR-0016), so a lead with 200 subjects is one batched run, not 200.

**Depth.** Each lead records how many hops its subjects are from a seed. Seeds are depth 0, and a lead proposed from the output of a depth-*n* lead is depth *n* + 1. The blackboard stops proposing beyond `blackboard.max_depth` (default 2, project config). The lead agent and the analyst can still propose deeper leads, because they choose deliberately.

**No duplicates.** The blackboard never proposes a lead whose specialist and subject set match an existing lead of the same investigation, whatever that lead's state. A dismissed lead stays dismissed. (The 2026-12-17 amendment below tightens this: no subject already in a lead of that specialist is proposed again.)

**Lifecycle.** proposed → approved → running → done or failed, and dismissed from proposed or approved. *Failed* keeps the error, and approving a failed lead again retries it. A lead that is running when its session ends, or when vante dies, goes back to *approved*.

**What a lead records:** its subjects, its specialist, a rationale, its scope, who proposed it (`blackboard`, `lead_agent` or `analyst`), its depth, an estimated cost (empty until budgets arrive in M4), the specialist's report or the error, the evidence of the adapter runs it produced, and timestamps.

**The auto-approve policy in M3** is `off` (the default) or `passive`, set in the project or investigation config. M4 extends the grammar with cost thresholds once budgets exist. `/auto <policy>` changes the policy for the current session only, and the audit log records the change; vante doesn't rewrite the analyst's config files.

## Considered Options

- One subject per lead with only a depth cap: one subfinder run would still propose hundreds of leads.
- Leaving fan-out to the lead agent: every new entity would cost an LLM call, and nothing deterministic would bound the backlog.
- Folding *failed* into *done* with an error note: the backlog couldn't show what needs a retry.

## Amendment (2026-12-17): specialists work on their subjects only; the blackboard proposes when a lead finishes

**A specialist runs adapters only on its lead's subjects**, never on entities its own runs found. Otherwise work would start on entities nobody approved, against ADR-0022, and the depth cap couldn't see it. Every expansion becomes a lead the analyst can see.

**The blackboard proposes once per lead, when it finishes**, done or failed, instead of after each adapter run. It collects the lead's new entities and proposes one lead per specialist that accepts any of them, at the finished lead's depth plus one. infra-mapper's `dns` and `subfinder` results become one follow-up proposal rather than several overlapping ones. Seed batches and runs outside any lead (`vante dev run`, depth 0) still propose once per batch or run.

**A lead's new entities** are those whose first evidence is a run from any attempt of that lead: the entity's lowest evidence ID in the store is one of the lead's runs. An interrupted lead that runs again re-finds what its first attempt stored, and ingest sees those entities as merges; counting every attempt keeps them from being lost. The duplicate rule above still prevents a second proposal.

**No overlapping proposals.** The duplicate rule is widened from the same subject set to any shared subject: when the blackboard proposes for a specialist, it leaves out entities that are already subjects of a lead for that specialist in the same investigation, whatever that lead's state, and proposes nothing if none are left. A failed lead proposes for what it found, and approving it again retries it, so the retry finds those entities again plus new ones. Exact-set matching would then propose a second lead that overlaps the first, and the blackboard would no longer propose once per lead. Now the retry proposes only the new ones. A subset of a dismissed lead's subjects isn't proposed again either.

**A lead's scope** is active if any adapter on its specialist's allowlist is active, whether or not that adapter can run when the lead is proposed. An adapter that is unavailable then, for example for a missing key, can become available before the lead starts, and a lead the `passive` policy approved must never get to run an active adapter.

**What a specialist accepts for proposals** is narrowed to the entity types at least one of its adapters available for proposals takes (ADR-0024). An adapter whose image isn't pulled counts as available for proposals everywhere, so seeds added by `vante inv new` get their proposals even before any image is pulled.

## M4 amendment: new seeds

[ADR-0027](0027-confirming-a-claim-does-not-start-work.md) changes the seed trigger from a new project entity to a new seed in the investigation. The adapter rule is unchanged.

## Superseded in part (2026-12-20)

Financial provisions superseded by [ADR-0030](0030-token-usage-and-external-billing.md). [ADR-0031](0031-investigation-scope-and-lead-approval.md) amends the auto-approve policy.
