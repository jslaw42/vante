# Analyst guide

Follow a fictional case from the first chat message to a reviewed claim and an investigation seed. The examples use `main`. Your IDs and the claims your model proposes may differ.

## Which version

Run `vante --help` and look for `open`, `providers` and `setup`. Release 0.1.0 predates these commands. It supports projects, investigations, inspection and export.

To install the development version, run the following command.

```sh
uv tool install git+https://github.com/jslaw42/vante
```

`main` is pre-alpha and may change without notice.

## Before you start

You need a container runtime for the OSINT tools and an OpenAI-compatible LLM endpoint for the agents. Run setup once, then create a project and an investigation.

```sh
vante setup                       # container runtime, adapter images, one provider and the lead model
mkdir acme-review && cd acme-review
vante init                        # vante.toml, the knowledge base and the artifact store
vante inv new acme --seed domain:example.com --purpose "Fictional training case"
vante open acme
```

`vante setup` stores the provider key in your OS keychain. Keys never go in a project's or investigation's `vante.toml`. The [provider guide](providers.md) covers configuration, keys, where your data goes, and how to approve a provider that a project or investigation selects.

`vante inv new` prints the seeds and the leads the blackboard proposes for them. By default, each proposed lead waits for your approval.

## The session

`vante open` shows the version, investigation, lead model and purpose, then each model the session may call and how its requests travel. The bottom panel holds the input and a footer with the lead model, the auto-approve policy, the session's token total and job counts.

Type plain text to talk to the lead agent. You can keep typing while jobs run. During a turn, slash commands run immediately and chat messages queue for the next turn. `/help` lists them all.

| Command | Does |
|---|---|
| `/leads [state]`, `/approve <ids>`, `/dismiss <ids>` | Work the lead backlog, for example `/approve l1 l3-l5` |
| `/auto [off\|passive\|on]` | Show or change the auto-approve policy for this session |
| `/run <specialist> <entity…>` | Create and approve a lead yourself |
| `/jobs [<lead-id>]`, `/cancel <lead-id>` | Show running work or cancel a job |
| `/entity <e-id>` | Show an entity, its relations and evidence |
| `/claims [all\|confirmed\|rejected\|<c-id>]` | List or inspect project claims |
| `/confirm <c-id>`, `/reject <c-id> [reason]` | Decide a claim |
| `/seed <type:value\|e-id>` | Add a seed to this investigation |
| `/usage [models\|adapters\|<lead-id>]`, `/status` | Token and adapter usage and the investigation's state |
| `/quit` | Exit after confirming cancellation of any running jobs |

`/graph` and `/report` are planned for M6 and say so if you type them. `vante graph` and `vante export --format graphml` already show the confirmed graph from the command line.

## From chat to claims

The lead agent can propose **claims** during an ordinary chat turn. Here is one possible exchange.

```text
› Jane Doe works at Acme Corp
Proposed c1 for review: person: Jane Doe
Proposed c2 for review: organization: Acme Corp
Proposed c3 for review: c1 -[employed_by]-> c2
```

A claim awaits your decision. It records the assertion, a confidence score, the agent's rationale and the evidence it rests on. When a claim comes from your message, vante stores that message, redacted, as analyst input evidence. Model output is never evidence. Only you can confirm or reject a claim, regardless of confidence or the auto-approve policy.

## Reviewing claims

Use `/claims` to see proposed claims across the project, oldest first. Use `/claims all` for the full history or filter with `/claims confirmed` and `/claims rejected`.

Inspect the relationship before deciding. The detail view shows the assertion, status, confidence score, rationale, originating investigation, evidence IDs and sources, endpoint states and any decision.

```text
/claims c3
```

**Confirm the endpoints first.** In this example, `/confirm c3` initially asks you to confirm `c1` first. If the evidence supports both entities and the relationship, run these commands one at a time.

```text
/confirm c1
/confirm c2
/confirm c3
```

Each confirmation adds analyst evidence. A matching hard identifier, such as a normalized email address, reuses the known entity. Confirming adds no seed and starts no work. Note the entity ID in the reply for later use.

**Reject an unsupported claim.** If the evidence instead points to a different organization, you could reject `c2` while it is still proposed.

```text
/reject c2 Wrong organization
```

The reason is optional and redacted before storage. The rejected claim keeps its evidence. The relation stays proposed as a **blocked claim**. Inspecting `/claims c3` explains why it cannot be confirmed.

You can review claims from any investigation in the project. The audit log records the **acting investigation** where you decided the claim, which can differ from the **originating investigation** where it was proposed. Decisions are final. Retrying the same tool call returns the original decision. New evidence can support a separate claim.

## Merging two entities

Suppose a later `same_as` claim links two Person entities, `e5` and `e7`. Review the oldest surviving ID, the redirect, and the affected evidence, attributes and relations before answering. The following excerpt shows the key lines.

```text
› /confirm c7
Keeps e5 (person: Jane Doe), the oldest ID
Merges e7 (person: J. Doe); e7 will redirect to e5
…
Merge e7 into e5 and confirm c7? [y/N]
```

Press Enter or answer `n` to cancel without changes. Answer `y` to merge. If the preview has changed in the meantime, run `/confirm c7` again to review it. Merges cannot be undone. Old IDs still resolve in leads, seeds and entity lookups. After this merge, `/entity e7` shows `Merged: e7 -> e5`.

## Choosing seeds

Add a typed value or use the ID of a confirmed entity. Replace `e5` with the ID from your session.

```text
/seed domain:example.org
/seed e5
```

Typed values follow the same rules as `inv new --seed`. Equal names can refer to different people or organizations, so use an entity ID to select an existing one. A claim ID is refused. For a confirmed entity claim, vante tells you which entity ID to use.

A new seed gets analyst evidence, an audit entry and any eligible blackboard proposals in one transaction. Repeating the same entity, even through a redirected ID, adds nothing. Another investigation can independently add that entity as a seed.

## Scope and approval

Every lead runs a specialist whose tools are either passive (they query third-party sources) or active (they touch systems the subject owns). The **investigation scope** decides which leads may run at all ([ADR-0031](adr/0031-investigation-scope-and-lead-approval.md)):

- Every investigation starts passive by default. Only the investigation's own `investigations/<name>/vante.toml` can permit active collection, with `allow_active = true`. A project default, an environment variable, the agents and the auto-approve policy can't.
- A lead outside the scope stays proposed with a visible reason, and `/approve` and `/run` refuse it. Nothing is called.
- If a specialist's scope widens after a lead was approved, the lead is **held for review** before anything runs, including when a session resumes.

The **auto-approve policy** decides which new proposals inside the scope run without your approval:

| Policy | Passive lead | Active lead |
|---|---|---|
| `off` (default) | You review | You review, if the scope permits it |
| `passive` | Approved | You review, if the scope permits it |
| `on` | Approved | Approved, if the scope permits it |

Set a default with `auto_approve` in the project or investigation `vante.toml`. `/auto` shows the current policy and `/auto passive` sets a session override that expires on exit. Changing policy leaves existing proposals untouched. The concurrency, depth and step limits still apply.

Provider approvals are separate: no policy approves a provider for you (see the [provider guide](providers.md#approving-providers-for-a-project)).

## Usage and billing

vante records the tokens each LLM call reports. Configure billing, spending limits and alerts with the gateway, provider or API service that charges you ([ADR-0030](adr/0030-token-usage-and-external-billing.md)).

| Command | What it shows |
|---|---|
| `/usage` | Calls and input, output and total tokens by role, across sessions |
| `/usage models` | The same by endpoint, configured model and reported model |
| `/usage l1` | One lead's usage |
| `/usage adapters` | Adapter runs, their subjects, and the subjects each adapter reported failed or rate limited |
| `/status` | Cumulative usage and the project's proposed claim count |

**Adapter rate limits.** An adapter backs off and retries when a service answers that it is rate limited or briefly failing, and honours the wait the service asks for. When the limit persists it reports the subject as rate limited, and the specialist stops calling that adapter for the rest of its lead and names what it didn't cover. vante counts adapter usage but sets no budget of its own, so set a request or spending limit in each paid service's dashboard.

Usage is per investigation. When a provider reports no counts, vante shows `unknown` rather than zero and marks totals that leave them out as `(partial)`. Older records without an endpoint appear under `unknown endpoint`. The footer shows only this session's total.

**Upgrading from an earlier `main`.** A config that still has a `[pricing]` table, or `VANTE_PRICING__*` variables, now fails to load with a message telling you to remove it. Your recorded usage is kept.

## Working offline

You can use the following commands without a provider or model.

- `vante ls`, `vante ls claims [--status …]`, `vante ls evidence`, `vante graph`, `vante export`, `vante doctor` (without `--test-llm`), `vante providers list`.
- A session opened with no lead model shows `no lead model` in its header. You can still list, inspect, confirm and reject claims, and use `/usage` and `/status`. Chat turns and specialist work need a model.
