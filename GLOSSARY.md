# vante

vante (from *advantage*) is an agent harness for OSINT work: a lead agent and specialist subagents collect, link and reason over open-source intelligence inside a persistent workspace that an analyst steers from the command line.

## Workspace

**Project**:
A case workspace that holds one shared knowledge base and any number of investigations into the same subject.
_Avoid_: Workspace, case file, engagement

**Investigation**:
A scoped line of inquiry inside a project, with its own seeds, leads, sessions and reports, that sees the whole project's knowledge.
_Avoid_: Run, job, task, scan

**Purpose**:
The analyst's stated reason for an investigation, recorded with it. It informs the lead agent and the audit log and never gates anything.
_Avoid_: Justification, authorization, mandate

**Seed**:
An entity the analyst selects as a starting point for an investigation by ID or typed value, such as `email:jane@acme.com`.
_Avoid_: Target, input, query

**Proposed entity**:
An entity **claim** awaiting review, including one extracted from chat or inferred from existing evidence. Confirming it establishes a fact, not a **seed**.
_Avoid_: Draft seed, suggestion

**Originating investigation**:
The **investigation** in which a **claim** was proposed. Its evidence can come from several investigations. For a specialist proposal, the origin also records the lead.

**Proposal key**:
An identifier for one claim proposal within its **originating investigation**. Retrying with that key returns the original claim, including its decision.

**Proposal outcome**:
Whether a proposal stored a new claim, retried an earlier proposal or reused an equivalent claim. Only a new claim triggers a transcript notice, immediately in chat or when its lead finishes.

**Equivalent claim**:
The same assertion on exactly the same evidence. Compare hard identifiers by normalized key and relations by their endpoints and type. Attributes must match. Only a retry can identify a soft entity claim, since one message may mention two people with the same name.

**Message key**:
A stable identifier for an analyst message within an investigation. Claims that cite the same message share its evidence record.

**Supporting message**:
An analyst's chat message that a proposed **claim** cites. It is stored once as analyst input evidence, however many claims cite it. A message no claim cites is not stored as evidence.

**Blocked claim**:
A proposed relation **claim** with a rejected entity claim as an endpoint. It stays proposed and visible, with an explanation, and can't be confirmed. Rejection never cascades to it.

**Acting investigation**:
The **investigation** in which the analyst confirmed or rejected a project claim.

**Analyst**:
The human who runs vante, steers investigations and confirms claims and leads.
_Avoid_: User (when the investigative role is meant), operator

## Knowledge

**Entity**:
A typed thing in the knowledge base, for example a Person, Organization, Username, Account, Platform, Breach, Email, Domain, IP, Certificate, URL or Document.
_Avoid_: Node, object, artifact (for this meaning)

**Normalized key**:
The canonical form of an entity's hard identifier, for example `jane@acme.com` for `Jane@ACME.com`. Entities of one type with the same normalized key are the same entity. Soft types (Person, Organization, Location, Document) have none.
_Avoid_: Canonical value, dedupe key, fingerprint

**Platform**:
An online service where people hold accounts, named like an Account's platform part, for example `github` or `mastodon.social`. `has_account_on` links an Email, Phone or Username to it when a source shows an account exists there but not which one (ADR-0032).
_Avoid_: Site, service, website (for this meaning)

**Breach**:
A named incident in which a service's or data collection's records were exposed, for example `adobe`. vante stores what a source says about the breach, never the exposed records (ADR-0037).
_Avoid_: Leak, dump, hack

**Shared mail domain**:
A domain whose addresses belong to unrelated people, such as `gmail.com` or the disposable `mailinator.com`. An email at one doesn't pivot to the domain.
_Avoid_: Free-mail domain, webmail

**Registry identifier**:
An authority's identifier for a Person or Organization, written `<scheme>:<value>` from a closed set of schemes, for example an LEI or a UK company number. It makes the soft entity merge automatically like a hard identifier (ADR-0035). `fr-officer` is the one scheme that isn't an authority's own identifier, because the French register gives officers none.
_Avoid_: External ID, registration number (as a general term)

**Relation**:
A typed, directed link between two entities, for example `resolves_to`, `registered`, `employed_by` or `uses_alias`.
_Avoid_: Edge, link, connection

**has_account_on**:
An Email, Phone or Username is tied to an account on a Platform. The account holder may be unknown.

**exposed_in**:
A source lists the Email in a Breach. This doesn't show that the owner had an account at the breached service.

**in_domain**:
An Email has the target Domain after its `@`.

**covers**:
A Certificate names the Domain in its subject or subject alternative names.

**in_netblock**:
An IP belongs to the allocation represented by the Netblock.

**officer_of**:
A Person or Organization holds or held a registered office in an Organization. This implies no employment.

**Snapshot attribute**:
An attribute that describes an entity at the time of a lookup, such as an IP's open ports. A later run of the same adapter replaces it; the earlier answer stays in that run's **artifact** (ADR-0039).
_Avoid_: Live data, volatile field

**Attribute snapshot**:
One adapter's newest answer for all its **snapshot attributes** on one entity, with the time of the lookup and the adapter run it rests on. An attribute it names but the entity lacks had no value then. "Snapshot" for short in output and exports.
_Avoid_: Observation, scan result

**Evidence**:
The record of where a piece of knowledge came from: an adapter run, an analyst input or a note, with its time, source and artifact.
_Avoid_: Source, proof, log entry

**Artifact**:
A content-addressed capture kept as evidence, such as a tool's output, an API response or a page capture. It is stored redacted (ADR-0014) and addressed by the hash of the stored bytes.
_Avoid_: Attachment, file, dump

**Fact**:
An entity or relation that rests directly on evidence.
_Avoid_: Finding (when the epistemic status matters)

**Claim**:
An inference or LLM extraction, with a confidence score and the evidence it rests on, which only becomes a fact when the analyst confirms it.
_Avoid_: Hypothesis, guess, finding

**vante ID**:
A per-project integer ID shown with a kind prefix: `e42` for an entity, `v103` for evidence, `c7` for a claim, `l12` for a lead.
_Avoid_: Handle, UUID, key

**Merge**:
Folding two entities that are the same thing into one. It happens automatically only on identical normalized hard identifiers; any other identity match is a claim.
_Avoid_: Dedupe, link, resolve

**Redirect**:
What a merge leaves behind: the merged-away entity's vante ID keeps resolving to the surviving entity, so earlier citations of it still work.
_Avoid_: Alias, tombstone, forward

**Merge preview**:
What confirming a `same_as` claim would do, shown before the analyst answers a second yes/no question: both entities, the surviving (oldest) ID, the redirect, and the evidence and relations that move. The merge commits only while the store still matches the preview the analyst approved.
_Avoid_: Diff, dry run

**Audit log**:
The append-only record of who did what in a project and when: an analyst, an auto-approve policy, the lead agent, the blackboard or vante itself, creating investigations, deciding claims, changing leads and changing policies.
_Avoid_: History, event log, journal

**Hard identifier**:
A value that identifies exactly one thing of its type once normalized, such as an email address, a domain, an IP, a bare username handle, a platform name, a breach name, or a platform plus its account ID. Entities with the same hard identifier are the same entity.
_Avoid_: Unique key, selector, strong identifier

## Work

**Lead**:
A proposed next step: a specialist to run against one or more subject entities, with a rationale and a scope. Lifecycle: proposed → approved → running → done or failed, or dismissed before it runs.
_Avoid_: Task, suggestion, next step, pivot

**Held for review**:
A **lead** that requires a fresh analyst decision because its scope widened or the investigation no longer permits it. An approved lead returns to proposed. A proposed or failed lead keeps its state. The audit log records why it was held.

**Open lead**:
A **lead** that is proposed, approved, running or failed: not yet done or dismissed. An investigation's open leads are its lead backlog.
_Avoid_: Pending lead, active lead, queue

**Lead dispatcher**:
The part of vante that runs approved leads, and the only thing that does: it starts each lead's specialist and marks the lead done or failed. It involves no LLM.
_Avoid_: Scheduler, executor, job queue

**Job**:
One execution of an approved **lead** by the **lead dispatcher**. A job can include several **adapter runs**.
_Avoid_: Task, adapter run

**Progress event**:
A notice that a model call, tool call or **adapter run** has started or finished during a **job**.
_Avoid_: Log entry, audit entry

**Job step**:
One model call, tool call or **adapter run** in a **job**, from the **progress event** that starts it to the one that finishes it. A specialist's step limit counts model turns, not job steps.
_Avoid_: Task, action

**Auto-approve policy**:
A rule for new **leads** the **blackboard** proposes within the **investigation scope**. `off` requires review, `passive` approves passive leads and `on` approves every permitted lead. Leads an LLM proposes always wait for the analyst (ADR-0034).
_Avoid_: Autopilot, auto mode

**Token usage**:
Input and output token counts reported by a **provider** for an LLM call. Missing counts remain unknown. A **partial total** adds only known counts and discloses missing data.
_Avoid_: Spend, cost

**Adapter usage**:
An investigation's **adapter runs** per adapter: how many runs, on how many subjects, and how many subjects it reported failed or **rate limited**. It is read from the evidence; vante sets no budget (ADR-0030).
_Avoid_: Quota, API spend

**Subject host**:
A host that equals or falls under a Domain the project holds as a fact or confirmed claim, or an IP the project holds. Fetching a page on one is active (ADR-0033).
_Avoid_: Target host, own site

**Untrusted text**:
Free text an adapter returns, such as page text, search snippets, profile bios and registry names. It is shown to models as data, can lead to claims, and never starts work by itself (ADR-0034).
_Avoid_: Tainted input, user content

**Investigation scope**:
The collection an **analyst** permits in one **investigation**. It starts passive. Only the analyst can explicitly enable active collection for that investigation.
The **auto-approve policy** operates within this boundary.

**Scope**:
Whether a lead is passive (only queries third-party sources) or active (touches systems the subject owns). It is the widest scope of the adapters on its effective allowlist for its subjects; a `per-host` adapter is active only on a **subject host** (ADR-0033). A **permitted lead** falls within the **investigation scope**.
_Avoid_: Mode, aggressiveness

**Test persona**:
A set of throwaway identities the author controls, such as an email, usernames and a domain, with known ground truth. An eval runs the north-star scenario against it.
_Avoid_: Target, dummy, fixture (for this meaning)

**Ground truth**:
What is known to be true about the **test persona**: its seeds, entities and relations, in a file kept outside the repository. An eval scores a run against it.

**False fact**:
In an eval, a relation an adapter recorded about at least one ground-truth entity that the ground truth does not list.

**False claim**:
A claim that the ground truth does not support, regardless of its decision.

**False merge**:
A confirmed `same_as` whose endpoints do not identify the same ground-truth entity, or an entity that combines several ground-truth entities.

**Oracle analyst**:
The eval's stand-in for the **analyst**. It confirms claims that match the **test persona**'s **ground truth** and rejects the rest, and approves proposed leads whose subjects are all in the ground truth and dismisses the rest, so an eval can pivot without a human.
_Avoid_: Fake analyst, bot

## Session

**Session override**:
An analyst's temporary change to a setting that expires when the session ends.

**Transcript**:
The scrollable record of the analyst's messages, replies from the **lead agent**, command output and notices. It starts at the session header on the alternate screen, rewraps on resize and keeps only its most recent entries.
_Avoid_: Prompt history, thread

**Saved transcript**:
The plain-text copy of the **transcript** that each session appends to its investigation's `transcript.txt`, redacted and without reasoning text. A dated line marks where each session starts.
_Avoid_: Log, session log, chat history

**Bottom panel**:
The area pinned below the **transcript** on the alternate screen where the analyst types, answers questions and follows **jobs**.
_Avoid_: Status bar, dashboard

**Agent tabs**:
The line in the **bottom panel** with one tab for the **lead agent** and one per **job**, queued, running or finished but not yet reported on by the lead agent. The lead agent's tab shows the **transcript**, a job's tab its **agent view**.
_Avoid_: Job list, tab bar

**Agent view**:
One **job** in full, drawn over the **transcript**: its lead's subjects and rationale, its **job steps**, the specialist's live reasoning and the outcome.
_Avoid_: Job detail, focus view

**Graph view**:
The view over the **transcript** that shows one entity with its neighbours and lets the analyst move from entity to entity.
_Avoid_: Graph explorer, browser, map

**Session summary**:
The redacted lines printed on the normal screen when a session ends: the investigation, the session's tokens across all roles and the counts of the investigation's proposed leads and the project's proposed claims still awaiting the analyst, followed by the path of the **saved transcript**.
_Avoid_: Exit report, brief

## Agents

**Lead agent**:
The one agent that talks with the analyst, keeps the brief, triages leads and delegates. It never collects data itself.
_Avoid_: Orchestrator, main agent, supervisor

**Specialist**:
A subagent described by a specialist definition, with a prompt, the entity types it accepts and the adapters it may use (for example `email-recon` or `infra-mapper`).
_Avoid_: Worker, tool agent, subagent (when a defined role is meant)

**Specialist definition**:
The file that declares a specialist: its name, the entity types it accepts, its adapter allowlist, optional model and optional limits on what the **blackboard** proposes, followed by its prompt.
_Avoid_: Specialist config, agent spec, manifest

**Effective allowlist**:
The adapters on a specialist's allowlist that it can use right now. For proposing leads it holds the runnable and pullable adapters; for starting a lead, the runnable ones plus, in a session, the pullable ones the analyst agreed to pull. A specialist is enabled exactly when its effective allowlist for proposing isn't empty; a disabled specialist proposes nothing, and `vante doctor` (and session start) reports it and why.
_Avoid_: Available tools, available adapters, active adapters

**Agent tools**:
The framework-free operations agents use to reach the knowledge base, bound to one investigation. Today they are graph queries: finding entities, their neighbors, the evidence behind an entity or relation, the **open leads** and one lead; the actions later work adds, such as running an adapter or proposing a lead, are agent tools too. They cite vante IDs, follow **redirects**, and when they truncate a result they name the call that lists the next page.
_Avoid_: Retrieval, RAG, memory

**Brief**:
The lead agent's rolling summary of an investigation: key entities, open questions and the state of the lead backlog.
_Avoid_: Memory, context, summary

**Report turn**:
A turn the lead agent takes on its own when specialists have reported back: it reads their reports, updates the brief, may propose leads and tells the analyst what changed.
_Avoid_: Callback, notification, update

**Specialist report**:
The text a **specialist** ends its **lead** with, stored on the lead and read by the lead agent in a **report turn**. It is written by an LLM, so it is neither a **fact** nor a **claim**.
_Avoid_: Report (on its own), result, summary

**Report**:
The document written about one **investigation** for a reader without vante, made of **statements** and the sources they rest on.
_Avoid_: Brief, export, specialist report

**Report agent**:
The agent that writes a **report**'s **statements** from the **facts** and proposed **claims** in the **report scope**. It collects nothing and proposes nothing.
_Avoid_: Writer, summarizer

**Statement**:
A sentence or short passage in a **report** together with the **facts** and **claims** it rests on. It is only as certain as the weakest of them.
_Avoid_: Finding, assertion, claim

**Report scope**:
What a **report** may draw on: the knowledge connected to its **investigation**'s **seeds**, whichever investigation found it, and the proposed **claims** about it. A namesake or an unrelated investigation's subject is outside it.
_Avoid_: Investigation scope (which governs passive and active work), coverage

**Corrective turn**:
The one extra model call an agent gets after a reply with a malformed tool call or an unknown tool, with a short validation error instead of running the call. A second invalid reply in a row fails the turn; a valid reply in between earns the next mistake its own corrective turn.
_Avoid_: Retry, repair, re-prompt

**Blackboard**:
The project knowledge base in its role as the coordination medium. It proposes **leads** by a fixed rule for new **entities** found by adapters and for newly added **seeds** in an **investigation**, even when the project already knows those seeds. A **specialist definition** can narrow the rule (ADR-0038).
_Avoid_: Event bus, queue

## Models

**Provider**:
A configured LLM endpoint: an alias the **analyst** chose in the global config for one OpenAI-compatible API base URL. vante has no built-in providers.
_Avoid_: Vendor, backend, LLM service, gateway (for this meaning)

**Model reference**:
The `provider:model` string that picks a model: a **provider** alias, a colon, then the model ID exactly as that provider expects it, for example `ollama:qwen3:32b`.
_Avoid_: Model name, model string

**Model role**:
The job a model is configured for: `lead` for the **lead agent**, `specialist` for **specialists** and `report` for the report agent. `specialist` and `report` default to the `lead` model.
_Avoid_: Tier, model slot

**Local provider**:
A **provider** whose endpoint is on the analyst's own machine, at `localhost` or a loopback IP. Every other provider is remote, one on a private network included.
_Avoid_: Self-hosted provider, offline model

**Trusted provider**:
A **provider** that the analyst's global **model role** defaults select, so they chose it for every project. Any other provider needs a **provider approval** before vante sends it anything.
_Avoid_: Default provider, allowed provider

**Provider approval**:
The **analyst**'s consent, remembered outside the **project**, that one project may send its evidence and conversations to one **provider** at one endpoint. Moving the project or changing the endpoint needs a new one.
_Avoid_: Allowlist, permission, grant

**Thinking**:
A **model role**'s requested reasoning effort, `off` by default. Reasoning text a **provider** returns is shown temporarily in the **transcript** for the length of one model call and never stored or sent back.
_Avoid_: Reasoning mode, chain of thought, thinking budget

**Connection check**:
The one GET of a **provider**'s models list that `vante doctor --test-llm`, or setup when the analyst asks, sends to see whether the endpoint answers and accepts the **provider key**. It never sends an inference request and says nothing about whether a model exists or supports tools.
_Avoid_: Connectivity check, probe (in user-facing text), health check, ping

**Provider key**:
The API key vante sends to a **provider** that requires authentication. It comes only from `VANTE_PROVIDERS__<ALIAS>__API_KEY`, `[providers.<alias>] api_key` in the global config or the OS keychain, where it is bound to the provider's endpoint. The provider SDK's own variables, such as `OPENAI_API_KEY`, are ignored.
_Avoid_: API token, LLM credential

## Collection

**Adapter**:
The unit that queries one source or tool and returns entities, relations and evidence in vante's schema.
_Avoid_: Plugin, module, integration, connector

**Container adapter**:
An adapter that runs an external tool (for example maigret or subfinder) inside a vante-maintained container image.
_Avoid_: Docker tool, tool image

**Module allowlist**:
The file in a container adapter's directory naming the wrapped tool's modules the adapter may run, such as `adapters/user-scanner/allowlist.toml`. A module is on it only if its check cannot notify the account holder, for example with a password-reset email. It differs from a specialist's adapter allowlist.
_Avoid_: Module list, enabled modules

**Adapter contract**:
The versioned record format every adapter returns: entities, relations, claims, subject outcomes and artifacts in vante's schema, preceded by a header naming the contract version and the adapter.
_Avoid_: Output format, protocol, API

**Adapter run**:
One execution of an adapter against a batch of input entities. It is the evidence every entity and relation it returned points to.
_Avoid_: Job, scan, execution

**Run request**:
What a caller asks the runner for: one **adapter run**, by adapter, input entities and investigation, with the **lead** it belongs to, if any. It can bring the effective config if that is already loaded, but never a service that outlives the run, such as the store or the adapter registry.
_Avoid_: Job, run context, run parameters

**Adapter manifest**:
An adapter's description of itself: its name and version, the entity types it accepts and produces, its scope, whether it takes a batch, and its timeout. It also lists the API keys it requires, whether it can run behind a proxy and, for a native adapter, whether it sends network traffic at all. It can state the source's **terms of use**. A container adapter's manifest adds its image, its resource limits and the config settings it receives, but has no version: a container adapter's version comes from its pinned image tag.
_Avoid_: Descriptor, metadata, spec

**Terms of use**:
What a source asks of those who use its data, such as no commercial use without a licence or giving credit. An **adapter manifest** states them where they apply, and `vante tools info` shows them. They gate nothing: following them is the analyst's responsibility.
_Avoid_: License (the wrapped tool's), policy, restriction

**Runnable**:
An adapter that can run right now: a native adapter, or a container adapter whose pinned image is pulled, in both cases with nothing in the config or environment that would make vante refuse the run.
_Avoid_: Available, installed, ready

**Pullable**:
A container adapter whose image `images.lock` pins but that isn't pulled yet, and that would otherwise be runnable (so a container runtime must be running; a missing or stopped runtime leaves it *unavailable*, not *pullable*). In a session, vante asks the analyst before pulling it; elsewhere it can't run until `vante tools pull`.
_Avoid_: Missing, not installed

**Unavailable**:
An adapter that is neither runnable nor pullable, always with the reason: vante would refuse to run it (no pinned image, a missing required key or **search instance**, an egress it can't use, a missing or stopped container runtime, or a runtime setup it can't use), or the analyst declined to pull it this session.
_Avoid_: Disabled (that is what a specialist is), broken, missing

**Run context**:
What the runner hands one adapter run: the input entities with their vante IDs, the run directory, the HTTP client set up with the egress, and the adapter's settings.
_Avoid_: Job, request, environment

**Container runner**:
The part of vante that executes a container adapter's run: it starts the pinned image with the hardening flags, passes the input on stdin, reads the contract records from stdout, and kills the container on timeout or cancellation.
_Avoid_: Executor, launcher, sandbox

**Run directory**:
The directory under the project that a container adapter run's container gets mounted at `/artifacts`. The run writes its raw captures there, vante redacts them and stores them as artifacts, and then removes the directory.
_Avoid_: Temp dir, scratch dir, artifact directory

**Hardening exception**:
A departure from the fixed container hardening (read-only root, dropped capabilities, the analyst's UID, the mounts, the network) that an adapter declares in its manifest. Config can't create one; `vante doctor` and `vante tools info` show it.
_Avoid_: Override, privilege, escape hatch

**Wrapper**:
The stdlib-only Python program in a container adapter's image that turns the adapter input into the tool's arguments and the tool's output into contract records.
_Avoid_: Shim, glue script, entrypoint

**Shared wrapper code**:
The stdlib-only Python package in `adapters/shared/` that wrappers import for what they have in common, such as reading the adapter input, writing records and speaking to a proxy. Every image that takes it is rebuilt under a new tag when it changes.
_Avoid_: Wrapper library, base wrapper, common module

**Replay**:
Running a wrapper over recorded tool output instead of the tool, so golden tests and an image's smoke test need no network.
_Avoid_: Dry run, mock run

**Archive capture**:
A copy of a page as the Internet Archive recorded it at one time, named by its 14-digit timestamp and the URL captured. `archive-page` reads the newest one with status 200 and an HTML type, raw, without the Wayback Machine's rewriting, so reading it touches nothing the subject owns.
_Avoid_: Snapshot, cached page

**Extracted text**:
A page's main text, as trafilatura takes it from a fetched HTML or XHTML page or an **archive capture**, kept as a `text/plain` artifact next to the page or capture. A plain-text page in UTF-8 is its own extracted text; one in another character set gets a UTF-8 copy. It is **untrusted text**; agents read it by evidence ID.
_Avoid_: Page content, scraped text

**Exchange**:
What one `fetch-page` fetch sent and got, kept as a JSON artifact: the request headers, the User-Agent among them, and every hop's URL, status and response headers, with the reason when the **destination check** refused a hop.
_Avoid_: HTTP log, transcript

**Destination check**:
What `fetch-page` checks before every request, redirects included: the URL is `http` or `https`, its host isn't a **subject host** in a passive run, and its address isn't loopback, private, link-local, multicast or otherwise not global. Under `direct` the wrapper resolves the host itself and connects only to the addresses it checked; behind a proxy, which resolves names, it can only refuse such IP literals and `localhost`. A refused hop fails the subject and stays in its **exchange**.
_Avoid_: SSRF filter, URL allowlist

**Native adapter**:
An adapter that runs inside vante itself: it queries a plain HTTP API (for example RDAP or crt.sh), or, like email-domain, derives its results from its input alone without any network.
_Avoid_: Built-in tool, API plugin

**Search instance**:
The analyst's own SearXNG server, with its JSON format enabled, that the web-search adapter queries. Its URL can carry credentials, so it comes only from `[search] url` in the global config or `VANTE_SEARCH__URL`. Without one, web-search is **unavailable**.
_Avoid_: Search engine, search backend, search provider

**Retry policy**:
How a **native adapter** retries one HTTP request: the waits before each retry, the longest `Retry-After` it honours and the statuses it retries, 429 and 5xx by default. Giving up reports the subject failed or **rate limited**.
_Avoid_: Backoff config, retry budget

**Request pace**:
A source's published rate limit, such as GLEIF's 60 requests a minute, which a **native adapter** keeps to by holding each request, retries included, until the limit has room for it. Every run calling the source in one vante process shares it. It follows the source's own limit and is not a budget of vante's.
_Avoid_: Throttle, quota, request budget

**Egress**:
The network route an adapter's traffic takes, for example direct or through a configured proxy. It is recorded with the evidence. An adapter that sends no traffic takes the egress `none`.
_Avoid_: Network mode, exit

**Egress profile**:
A named egress defined in the global config: the built-in `direct`, or a proxy URL such as `socks5h://127.0.0.1:9050`. Any config layer selects one by name, and evidence records its name and proxy scheme. A *proxy profile* is any egress profile other than `direct`.
_Avoid_: Proxy setting, network profile

**Egress pin**:
A project's choice of egress profile for one adapter (`[egress.adapters] <adapter> = "<profile>"`). It wins over every config layer's selection, for example to keep an adapter that can't use a proxy on `direct`.
_Avoid_: Egress override, adapter route

**Egress forwarder**:
A relay container vante starts for each proxied container adapter run. It is the only thing the tool's container can reach, and it passes the traffic on to the egress profile's proxy.
_Avoid_: Sidecar, proxy container, gateway

**Egress network**:
The per-run `--internal` Docker network, `vante-egress-<token>`, that a proxied container adapter run's container joins. Its only other member is the egress forwarder, so the container has no other route out. The recorded command shows it as `<egress-network>`.
_Avoid_: Proxy network, sandbox network

**Lease**:
The `vante.expires=<unix time>` label on everything vante starts for a container adapter run. Past it, the run's leftovers are stale, and the next run or `vante doctor` removes them. Anything without a lease is left alone.
_Avoid_: Expiry, TTL, deadline

**Leftover**:
A container or network labelled `vante.run` that is still there after the run that started it. It is stale once its lease is past; one without a lease is reported but never removed.
_Avoid_: Orphan, zombie, garbage

**Adapter key**:
An API key an adapter's manifest lists in `required_keys`, by name. It comes only from `[keys] <name>` in the global config, `VANTE_KEYS__<NAME>` or the OS keychain (service `vante`, account `keys.<name>`).
_Avoid_: Token, credential, secret (for this meaning)

**Redaction**:
Replacing every configured secret of at least 8 characters, an **adapter key** or **provider key** resolved from the keychain included, with `[REDACTED:<config key>]` before vante stores, logs or shows anything. It also catches the secret percent-encoded in a URL, escaped by Python's `repr` or JSON, or shortened in the middle (ADR-0014).
_Avoid_: Masking, scrubbing, sanitizing

**Error log**:
The file in the analyst's user-local state, `vante.log`, that keeps the traceback of each unexpected error vante only shows as a message. It is redacted, readable only by its owner and never part of a project (ADR-0014).
_Avoid_: Session log, debug log

**Contract record**:
One line of an adapter's JSONL output: a header, entity, relation, claim, outcome or artifact record.
_Avoid_: Message, event, row

**Subject outcome**:
An adapter's report that one input entity's results aren't complete: it failed, remained rate limited, or the source has more matches than the adapter keeps (`incomplete`). It carries the source's total when that is more than the run read. The run can still yield facts, for this subject and the others.

**Name split**:
One way to read a Person's name as first names and a family name: first names first, unless a comma marks the family name. `recherche-entreprises` searches for each split, because the French register takes the two apart. A name written "FAMILY, First names" has only one.
_Avoid_: Name parse, name variant

**Rate limited**:
The **subject outcome** of a source that kept answering 429 after the adapter backed off and retried, or that blocks vante for going over its limits. It is not a failure. A specialist doesn't call that adapter again for the rest of its lead.
_Avoid_: Throttled, quota exceeded

**Adapter input**:
What a container adapter reads on stdin: the contract version, the adapter run's input entities with their vante IDs, the adapter's non-secret settings and optionally the project's subject hosts.
_Avoid_: Request, payload, job spec

**Ref**:
A batch-local name an adapter gives a new entity in its output, so that relations and claims in the same output can point to it before it has a vante ID.
_Avoid_: Temp ID, local ID

**Ingest**:
Checking one adapter run's contract records and storing them with the run's evidence, all or nothing. It is the one path every adapter's output takes into the knowledge base, so the provenance rule is enforced there.
_Avoid_: Import, load, parse

**Adapter registry**:
Every adapter vante knows, native and container, by name and kind. A container adapter whose image `images.lock` doesn't pin is listed but can't run.
_Avoid_: Catalog, plugin list
