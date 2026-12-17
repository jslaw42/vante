# Leads have subject sets; the blackboard groups and caps its proposals

This amends ADR-0007, whose leads had a single subject entity and could name an adapter instead of a specialist. A lead now always names a specialist, since only specialists are started by the lead dispatcher (ADR-0022).

One subfinder run can return hundreds of hosts. If every new Domain proposed its own infra-mapper lead, one run would flood the backlog, and under an auto-approve policy it would start hundreds of LLM runs. So a lead has **one or more subject entities**, all of types its specialist accepts. After an ingest, the blackboard collects the **new** entities of one adapter run (or one batch of seeds) and proposes **one lead per specialist** that accepts any of them. Merging evidence into an entity that already existed proposes nothing. Adapters already take batches (ADR-0016), so a lead with 200 subjects is one batched run, not 200.

**Depth.** Each lead records how many hops its subjects are from a seed. Seeds are depth 0, and a lead proposed from the output of a depth-*n* lead is depth *n* + 1. The blackboard stops proposing beyond `blackboard.max_depth` (default 2, project config). The lead agent and the analyst can still propose deeper leads, because they choose deliberately.

**No duplicates.** The blackboard never proposes a lead whose specialist and subject set match an existing lead of the same investigation, whatever that lead's state. A dismissed lead stays dismissed.

**Lifecycle.** proposed → approved → running → done or failed, and dismissed from proposed or approved. *Failed* keeps the error, and approving a failed lead again retries it. A lead that is running when its session ends, or when vante dies, goes back to *approved*.

**What a lead records:** its subjects, its specialist, a rationale, its scope, who proposed it (`blackboard`, `lead_agent` or `analyst`), its depth, an estimated cost (empty until budgets arrive in M4), the specialist's report or the error, the evidence of the adapter runs it produced, and timestamps.

**The auto-approve policy in M3** is `off` (the default) or `passive`, set in the project or investigation config. M4 extends the grammar with cost thresholds once budgets exist. `/auto <policy>` changes the policy for the current session only, and the audit log records the change; vante doesn't rewrite the analyst's config files.

## Considered Options

- One subject per lead with only a depth cap: one subfinder run would still propose hundreds of leads.
- Leaving fan-out to the lead agent: every new entity would cost an LLM call, and nothing deterministic would bound the backlog.
- Folding *failed* into *done* with an error note: the backlog couldn't show what needs a retry.
