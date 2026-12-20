# Analyst guide

This guide walks through an investigation in an interactive session: opening it, turning what you say into claims, reviewing and merging them, choosing seeds, controlling what runs and checking model usage. It describes `main`. The latest release (0.1.0) predates the session; see [Which version](#which-version).

Every name, domain and ID below is fictional. `example.com` and `example.org` are reserved for documentation.

## Which version

| | Release 0.1.0 (`uv tool install vante`) | `main` |
|---|---|---|
| `vante init`, `inv new --seed`, `ls`, `graph`, `export`, `tools`, `doctor` | Yes | Yes |
| `vante setup`, `vante providers`, `vante open` and everything in this guide | No | Yes |

To try `main` before the next release:

```sh
uv tool install git+https://github.com/jslaw42/vante
```

`main` is pre-alpha and may change without notice.

## Before you start

You need a container runtime for the OSINT tools and an OpenAI-compatible LLM endpoint for the agents. Run the one-time setup, then create a project and an investigation:

```sh
vante setup                       # container runtime, adapter images, one provider and the lead model
mkdir acme-review && cd acme-review
vante init                        # vante.toml, the knowledge base and the artifact store
vante inv new acme --seed domain:example.com --purpose "Fictional training case"
vante open acme
```

`vante setup` stores the provider key in your OS keychain. Keys never go in a project's or investigation's `vante.toml`. The [provider guide](providers.md) covers configuration, keys, where your data goes, and how to approve a provider that a project or investigation selects.

`vante inv new` prints the seeds and the leads the blackboard proposes for them. Nothing runs until a lead is approved.

## The session

`vante open` shows the version, investigation, lead model and purpose, then each model the session may call and how its requests travel. The bottom panel holds the input and a footer with the lead model, the auto-approve policy, the session's token total and job counts.

Type plain text to talk to the lead agent. Slash commands run at once, even during a turn. `/help` lists them all.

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
| `/usage [models\|<lead-id>]`, `/status` | Token usage and the investigation's state |
| `/quit` | Exit; asks before cancelling running jobs |

`/graph` and `/report` are planned for M5 and say so if you type them. `vante graph` and `vante export --format graphml` already show the confirmed graph from the command line.

## From chat to claims

When you tell the lead agent something it can record, it proposes **claims** in the same turn. Each claim is announced once:

```text
› Jane Doe works at Acme Corp
Proposed c1 for review: person: Jane Doe
Proposed c2 for review: organization: Acme Corp
Proposed c3 for review: c1 -[employed_by]-> c2
```

A claim is not a fact. It records the assertion, a confidence, the agent's rationale and the evidence it rests on. When a claim comes from your message, vante stores that message, redacted, as analyst-input evidence. Model output is never evidence. Confidence and the auto-approve policy never decide a claim; only you do.

## Reviewing claims

Claims belong to the project, so you can review them from any investigation.

```text
/claims              proposed claims, oldest first, with their originating investigation
/claims all          include decided claims; also /claims confirmed and /claims rejected
/claims c3           assertion, status, origin, confidence, rationale, evidence and endpoints
/confirm c1          make it a fact
/reject c3 not at Acme
```

Each decision is recorded in the audit log together with the investigation you made it in, which can differ from the claim's origin. Decisions are final: a second decision on the same claim fails and changes nothing, and a model proposing a rejected claim again gets the rejection back.

**Confirming starts no work.** `/confirm c1` answers `Confirmed c1 (person: Jane Doe) in acme: fact e5. Confirming adds no seed and starts no work.` To investigate a confirmed entity, add it as a seed.

**Relations wait for their endpoints.** Confirming `c3` before `c1` and `c2` fails with `confirm c1 first`. If you reject an endpoint, the relation becomes a **blocked claim**: it stays visible, `/claims c3` explains `Blocked: endpoint c2 was rejected, so this relation can't be confirmed.`, and it can't be confirmed. Rejections never cascade.

## Merging two entities

A `same_as` claim says two confirmed entities are the same. `/confirm` on it shows a merge preview first: which ID survives (the oldest), which one will redirect to it, and the evidence and relations that move. Then it asks `[y/N]`.

```text
› /confirm c7
Keeps e5 (person: Jane Doe), the oldest ID …
e7 will redirect to e5 …
```

Answer `n` and nothing changes: `Merge cancelled; c7 stays proposed and nothing changed.` Answer `y` and the entities merge. The old ID keeps working everywhere, including in leads and seeds: `/entity e7` shows the survivor with `Merged: e7 -> e5`. Merges can't be undone in this version.

## Choosing seeds

Seeds are what an investigation works from. Add them explicitly:

```text
/seed domain:example.org    a typed value, validated and normalized like inv new --seed
/seed e5                    a confirmed entity, by ID
```

Use an ID to choose between people or organizations with the same name. A claim ID is refused with a hint, such as `c1 was confirmed as e5; seed e5` or `c3 was rejected; only a confirmed entity can be a seed`.

A new seed gets analyst evidence, an audit entry and the blackboard's proposals in one step. Adding the same seed again, even through a redirected ID, adds nothing: `e5 (person: Jane Doe) is already a seed of acme; nothing added.` The same entity can still become a seed of another investigation.

## Scope and approval

Every lead runs a specialist whose tools are either passive (they read public sources) or active (they touch systems the subject owns). The **investigation scope** decides which leads may run at all ([ADR-0031](adr/0031-investigation-scope-and-lead-approval.md)):

- Every investigation is passive. Only the investigation's own `investigations/<name>/vante.toml` can permit active collection, with `allow_active = true`. A project default, an environment variable, the agents and the auto-approve policy can't.
- A lead outside the scope stays proposed with a visible reason, and `/approve` and `/run` refuse it. Nothing is called.
- If a specialist's scope widens after a lead was approved, the lead is **held for review** before anything runs, including when a session resumes.

The **auto-approve policy** decides which new proposals inside the scope run without your approval:

| Policy | Passive lead | Active lead |
|---|---|---|
| `off` (default) | You review | You review, if the scope permits it |
| `passive` | Approved | You review, if the scope permits it |
| `on` | Approved | Approved, if the scope permits it |

Set a default with `auto_approve` in the project or investigation `vante.toml`. `/auto` shows the current policy and `/auto passive` changes it for this session only. A change applies to new proposals: the leads already waiting stay as they are. The concurrency, depth and step limits still apply.

Provider approvals are separate: no policy approves a provider for you (see the [provider guide](providers.md#approving-providers-for-a-project)).

## Usage and billing

vante records the tokens each LLM call reports. It doesn't price them: billing, spending limits and alerts belong to your gateway, provider or API service, so set them there ([ADR-0030](adr/0030-token-usage-and-external-billing.md)).

```text
/usage          calls and input, output and total tokens by role, across sessions
/usage models   the same by endpoint, configured model and reported model
/usage l1       one lead's usage
/status         includes the cumulative total and the project's proposed claim count
```

Usage is per investigation. When a provider reports no counts, vante shows `unknown` rather than zero and marks totals that leave them out as `(partial)`. Older records without an endpoint appear under `unknown endpoint`. The footer shows only this session's total.

**Upgrading from an earlier `main`.** A config that still has a `[pricing]` table, or `VANTE_PRICING__*` variables, now fails to load with a message telling you to remove it. Your recorded usage is kept.

## Working offline

These run no LLM and need no provider or model:

- `vante ls`, `vante ls claims [--status …]`, `vante ls evidence`, `vante graph`, `vante export`, `vante doctor` (without `--test-llm`), `vante providers list`.
- A session opened with no lead model shows `no lead model` in its header. You can still list, inspect, confirm and reject claims, and use `/usage` and `/status`. Chat turns and specialist work need a model.
