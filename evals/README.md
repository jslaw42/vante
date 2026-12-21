# Evals

Evals measure vante against the real world with real models. They live here, outside the wheel and outside pytest's run. ruff and ty check them like the rest of the repository, and `tests/test_eval_*.py` test their scoring offline.

## The north-star eval

The north-star eval runs the [north-star scenario](../docs/design.md#north-star-scenario) against the **test persona** and scores the result against the persona's **ground truth** ([M5 spec](../docs/m5.md#eval)).

```sh
uv run python -m evals.north_star --ground-truth ~/vante-persona/persona.toml --project ~/vante-evals/2026-12-21
```

It works like this:

1. It creates a project in `--project`, which must not hold one yet. The project config sets `auto_approve = "passive"` and `[blackboard] max_depth = 3`. Everything else comes from your global config: the models, the search URL and the Companies House key.
2. It creates the investigation `north-star` with the ground truth's seeds. The blackboard proposes their leads, and the passive policy approves them.
3. It opens the investigation in a headless session, the same session `vante open` runs, and the **oracle analyst** takes the analyst's place. Whenever the session is idle, the oracle analyst decides everything that waits for it, typing the analyst's commands:
   - It confirms a claim that matches the ground truth and rejects any other, giving the reason. A claim about another claim waits until that claim is decided.
   - It approves a proposed lead whose subjects are all in the ground truth. It dismisses any other lead, including one the investigation scope doesn't permit.
   - Once it has confirmed claims, it asks the lead agent which leads to follow next, since confirming starts no work.
4. It stops when nothing is left to decide, after `--max-rounds` rounds of decisions (50 by default), or after `--time-limit` minutes. If the lead agent leaves a pending report after delivery stops, it scores the partial run and records why it stopped. It then quits the session and cancels any lead still running.
5. It scores the project against the ground truth and writes the report into the project directory as `north-star-<time>.json` and `north-star-<time>.md`. The session's transcript is in `investigations/north-star/transcript.txt`.

The oracle analyst answers **yes** to every question the session asks. A run approves your configured providers for the eval project, pulls missing adapter images and makes the merges it confirmed. Pull the images first with `vante tools pull` if you want to keep the pulls out of the run's time, and check your setup with `vante doctor`.

`--score-only` scores an earlier run's project again, for instance after you correct the ground truth. It writes a new report next to the old one. The decisions then show the reasons the store recorded, which leaves out the reasons for confirmations, approvals and dismissals.

Keep the ground truth and every eval project **outside the repository**. Both describe the persona, and the eval refuses paths inside the repository. Compare runs by keeping each run in its own project directory and diffing their JSON reports.

## Setting up the test persona

The persona is a set of throwaway identities you control. Never use a real person's data or an address that receives anyone else's mail.

- [ ] **Domain and website.** Register a domain for the persona, for example `persona-acme.example`, and serve a small website on it over HTTPS. The certificate shows up in Certificate Transparency logs, which `crtsh` reads.
- [ ] **Email.** Create a mailbox on the persona domain, for example `jane@persona-acme.example`. `email-domain` derives the domain from the address. An address at a shared mail domain such as gmail.com leads nowhere.
- [ ] **Team page.** Add a team page that names the persona and their employer, for example "Jane Doe is head of security at ACME PLC", and mention the email address on the site so a search finds it.
- [ ] **Archive.** Save the team page in the Internet Archive (Save Page Now). In a passive investigation, `page-reader` reads only archived copies of pages on subject hosts.
- [ ] **Search.** Check that your SearXNG instance finds the email address as an exact phrase. Allow a few weeks for indexing.
- [ ] **Platforms.** Register the email on several platforms that `adapters/user-scanner/allowlist.toml` lists. Verify the allowlist against the persona's inbox as `docs/m5.md` describes before you rely on it.
- [ ] **Handle.** Choose a handle, for example `janedoe-acme`, and use it as the username on some of those platforms and on some of the sites maigret checks. Avoid a handle other people already use, or expect false facts from their accounts.
- [ ] **Corporate reference.** Name one large public UK company with an LEI as the employer. It is a fixed reference, not a target. Its ground truth is only what its GLEIF and Companies House records say.
- [ ] **Configuration.** Set the lead model, the specialist model if it differs, `[search] url` and the Companies House key in your global config or `VANTE_*` variables.
- [ ] **Ground truth.** Write the ground truth below, outside the repository.

## Ground-truth format

The ground truth is a TOML file:

```toml
# What the eval asks; defaults to "Who is behind <seeds>?".
purpose = "Who is behind jane@persona-acme.example?"

# The investigation's seeds, as `vante inv new` takes them. Seeds are true but not scored.
seeds = ["email:jane@persona-acme.example"]

[[entities]]
type = "domain"
value = "persona-acme.example"

[[entities]]
type = "username"
value = "janedoe-acme"

[[entities]]
type = "platform"
value = "github"

[[entities]]
type = "person"
value = "Jane Doe"

[[entities]]
type = "organization"
value = "ACME PLC"
# Other spellings of the same entity, such as a registry's.
aliases = ["ACME PUBLIC LIMITED COMPANY"]
# Registry identifiers of a person or organization, as vante writes them.
identifiers = ["lei:213800ABCDEFGHIJKL12", "gb-coh:01234567"]

[[entities]]
type = "url"
value = "https://persona-acme.example/team"
# True, but a run isn't expected to find it: not counted as missing.
required = false

[[relations]]
source = "email:jane@persona-acme.example"
type = "in_domain"
target = "domain:persona-acme.example"

[[relations]]
source = "email:jane@persona-acme.example"
type = "has_account_on"
target = "platform:github"

[[relations]]
source = "person:Jane Doe"
type = "employed_by"
target = "organization:ACME PLC"
```

- `type` is a vante entity or relation type (see `GLOSSARY.md` and `vante.schema`). Values follow the type's format: a platform by its stable name, an account as `<platform>:<account ID>`, a certificate by its SHA-256 fingerprint.
- A relation's `source` and `target` are `type:value` of a seed or a listed entity, by its value or an alias. A relation must be one vante allows between those types. There is no `same_as`: list one entity with aliases or identifiers instead.
- An entry is `required = true` unless it says otherwise. One that isn't required doesn't count as missing when a run doesn't find it.

Entities match the way vante merges them. A hard identifier, such as an email, domain, URL or platform, matches by its normalized key, so any spelling vante accepts matches. A person or organization matches a shared registry identifier first. A different identifier in a scheme both carry rules a match out, so a namesake company with its own LEI is another company. Otherwise its value or an alias matches, ignoring case and spacing. Two entries of the same type may not share a value.

List everything adapters will find about the persona: the platforms the email and the handle are on, the domain's subdomains, name servers, addresses and certificates, and the reference company's parents and officers as GLEIF and Companies House list them (`officer_of`, with the registry's spelling of each name as an alias). A first run shows what you missed. Add what is true, mark it `required = false` if a run needn't find it, and score the run again with `--score-only`.

## Reading the report

Each ground-truth entity and relation other than the seeds is one of:

- **fact**: in the knowledge base on an adapter run's evidence of its own;
- **confirmed**: in the knowledge base only through a claim the analyst confirmed;
- **proposed**: asserted by a claim still waiting for a decision;
- **missing**: none of these.

The summary counts only required entries. The report also lists:

- **False facts**: relations an adapter recorded with a ground-truth entity at either end that the ground truth doesn't list, such as another person's account under the persona's handle.
- **False claims**: claims, decided or not, that assert what the ground truth doesn't hold. An entity claim is false unless it is exactly one ground-truth entity.
- **False merges**: confirmed same_as claims whose merged entity isn't exactly one ground-truth entity, and entities that conflate several ground-truth entities, however they merged.
- **Oracle decisions**: every claim confirmed or rejected and every lead approved or dismissed as the analyst, with the oracle's reason.
- **Leads by state**, **adapters** with their runs, subjects and the subjects they reported failed or rate limited, and **tokens by role**. The report lists failed or refused adapter calls separately from subject outcomes, using the redacted specialist checkpoints while they are available. A token count is unknown when no call reported it, and partial when some didn't.
