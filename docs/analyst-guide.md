# Analyst guide

Follow a fictional case from the first chat message to a reviewed claim and an investigation seed, then follow one email address across accounts, breaches, infrastructure, web pages and company registers. The examples use `main`. Your IDs and the claims your model proposes may differ.

## Which version

Run `vante --help` and look for `open`, `providers` and `setup`. Release 0.1.0 predates these commands. It supports projects, investigations, inspection and export. Release 0.2.0 adds sessions, claims and leads. Release 0.3.0 adds the specialists `email-recon`, `username-hunter`, `page-reader` and `org-profiler`, with their sources for people, web pages and companies. It also adds certificates, registration data and IP lookups to `infra-mapper`.

`shodan`, `xposedornot`, `gravatar` and `recherche-entreprises` came after 0.3.0. Run `vante tools list` and look for them. If they are missing, your version predates them. The specialist `person-profiler` came after 0.3.0 too. `vante doctor` lists it if your version has it.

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

If your LLM calls go through a proxy (`llm.egress`), vante accepts only certificates from public CAs. It refuses an endpoint whose CA is installed only in your operating system, or one that leaves out an intermediate certificate, and the error says why. Without a proxy, such a CA works as usual. See [Certificates through a proxy](providers.md#certificates-through-a-proxy).

`vante inv new` prints the seeds and the leads the blackboard proposes for them. By default, each proposed lead waits for your approval.

Most sources work without further setup. Web search and the UK company register each need one more step; see [Sources and keys](#sources-and-keys).

## Sources and keys

vante collects through **adapters**. Container adapters run a tool in a hardened container from an image that `vante setup` or `vante tools pull` downloads. Native adapters run inside vante. Every adapter that sends traffic follows the egress profile, as the design describes under [Egress](design.md#egress-adr-0021).

| Adapter | Kind | Looks up | Records | Needs |
|---|---|---|---|---|
| `dns` | native | domain | DNS records | nothing |
| `subfinder` | container | domain | subdomains from passive sources | nothing |
| `crtsh` | native | domain | subdomains and certificates from certificate transparency logs | nothing |
| `rdap` | native | domain, IP | registrar, name servers, unredacted registrants, IP allocations and their holders | nothing |
| `email-domain` | native, no network | email | the address's domain, skipping shared mail domains | nothing |
| `shodan` | native | IP | open ports, software, hostnames, tags and unconfirmed vulnerabilities, as Shodan last saw them | nothing |
| `user-scanner` | container | email | platforms the address is registered on | nothing |
| `xposedornot` | native | email | breaches that list the address | nothing |
| `gravatar` | native | email | the Gravatar profile and the accounts verified on it; the name and company as claims | nothing |
| `maigret` | container | username | accounts with that handle on the 500 top-ranked platforms in maigret's database | nothing |
| `web-search` | native | email, username, organization | result URLs with title and snippet | a search instance |
| `archive-page` | container | URL | the newest Internet Archive capture and its text | nothing |
| `fetch-page` | container | URL | the live page and its text | nothing |
| `gleif` | native | organization | LEI records, legal parents | nothing |
| `companies-house` | native | organization, person | UK companies and their officers | the `companies_house` key |
| `recherche-entreprises` | native | organization, person | French companies and their officers | nothing |

`vante tools list` shows every adapter with its scope and pull status. `vante tools info <adapter>` shows its manifest and limits, and the source's terms of use where the manifest states any. See [Terms of use](#terms-of-use).

### Web search

`web-search` queries your own [SearXNG](https://docs.searxng.org/) instance. vante keeps search results as evidence, which the terms of commercial search APIs don't allow, so web search needs a search instance you run.

1. Run SearXNG somewhere you control, for example on this machine. Follow [SearXNG's installation guide](https://docs.searxng.org/admin/installation.html).
2. Enable the JSON format in its `settings.yml`. SearXNG answers JSON requests with `403 Forbidden` until you do.

   ```yaml
   search:
     formats:
       - html
       - json
   ```

3. Check that it answers, here for an instance on port 8888.

   ```sh
   curl 'http://127.0.0.1:8888/search?q=test&format=json'
   ```

4. Add the instance to the global config, `~/.config/vante/config.toml` (`$XDG_CONFIG_HOME/vante/config.toml` if you set that variable). vante appends `/search` itself.

   ```toml
   [search]
   url = "http://127.0.0.1:8888"
   ```

The URL may carry a user name and password, so only the global config or `VANTE_SEARCH__URL` can set it. An instance off the loopback must use `https://` to carry them.

A search follows `web-search`'s egress profile. Under a proxy profile, vante refuses to reach a loopback instance, because `localhost` would mean the proxy's host. Pin `web-search` to `direct` in the project's `vante.toml`.

```toml
[egress.adapters]
web-search = "direct"
```

SearXNG's own requests to search engines follow SearXNG's settings, not vante's egress profile.

### Companies House key

`companies-house` needs a free key for the Companies House public data API.

1. Register on the [Companies House developer hub](https://developer.company-information.service.gov.uk/) and create an application.
2. Add a **REST** API key to it.
3. Give vante the key. Like every secret, it never goes in a project's or investigation's `vante.toml`. The OS keychain keeps it out of files: store it under service `vante` and account `keys.companies_house`, for example with `uvx keyring set vante keys.companies_house`.

vante looks for the key in `VANTE_KEYS__COMPANIES_HOUSE` and the global config first, then in the keychain. A key in the global config looks like this.

```toml
[keys]
companies_house = "your-key"
```

### Checking what can run

Run `vante doctor` after setup. It lists each adapter as able to run or not, with the reason, and each specialist with the adapters it can use. Without a search instance or the key, the other adapters keep working. In the following excerpt, neither is set, so `org-profiler` runs with `gleif` and `recherche-entreprises` only, and `person-profiler` with `recherche-entreprises` only.

```text
Adapters, under the egress profile direct (the default)
  …
  ✗ companies-house       can't run: it needs the companies_house key; set [keys] companies_house in the global config or VANTE_KEYS__COMPANIES_HOUSE, or store it in the OS keychain (service vante, account keys.companies_house)
  …
  ! web-search            can't run: web-search needs a search instance; set [search] url in the global config or VANTE_SEARCH__URL
Specialists
  …
  ! org-profiler    enabled (adapters: gleif, recherche-entreprises; unavailable: companies-house: …; web-search: …)
  …
  ! person-profiler enabled (adapters: recherche-entreprises; unavailable: companies-house: …)
…
Something selected can't run.
```

A missing search instance is a warning, because web search is optional. A missing key fails the check, so `vante doctor` exits with an error until you add the key. You can still open sessions without it.

The lead agent is told the same, so it doesn't propose work that can't run. An image that isn't pulled shows `(not pulled)` next to the adapter, and `vante tools pull <adapter>` fetches it. Without a container runtime, the container adapters can't run and `page-reader`, which needs one, is disabled.

### Adapter settings

These settings go in the global config or the project's `vante.toml`. The defaults suit most cases.

| Setting | Default | Does |
|---|---|---|
| `[maigret] top_sites` | `500` | How many of maigret's top-ranked sites it checks |
| `[crtsh] max_certificates` | `20` | How many of a domain's newest certificates it downloads; `0` records names only |
| `[web_search] results` | `10` | How many results it keeps per search |
| `[fetch_page] user_agent` | a current desktop browser's | The `User-Agent` fetch-page sends and records |
| `[gleif] max_matches` | `5` | How many LEI records it keeps per name, at most 20 |
| `[companies_house] max_matches` | `5` | How many companies it reads officers for per organization name, 1 to 100 |
| `[companies_house] max_people` | `10` | How many results of an officer search it reads per person's name, 1 to 100 |
| `[recherche_entreprises] max_matches` | `5` | How many companies it reads per organization name, 1 to 25 |
| `[recherche_entreprises] max_people` | `10` | How many people it records per person's name, and how many companies it reads for each [name split](#what-a-search-returns), 1 to 25 |

### Company registers

| Register | Covers | Key | Records |
|---|---|---|---|
| `gleif` | Companies in any country that have an LEI | none | The company with its LEI and, for UK, French and German companies where vante can read it, its number in the national register. Its direct and ultimate parents. No officers. |
| `companies-house` | United Kingdom | `companies_house`, free | The company with its company number, and its current and resigned officers with their roles and dates |
| `recherche-entreprises` | France | none | The company with its SIREN, and the officers the register lists with their roles, without dates |

None of them has a monthly limit. [Usage and billing](#usage-and-billing) lists the limits they do have.

**Germany is covered by GLEIF only.** vante can find a German company only if it has an LEI. It doesn't find the company's officers, and it can't find German companies by person.

**`org-profiler` chooses the registers.** It is told to run `gleif` first, then only the national registers of the countries its evidence points to, such as the address in a fitting LEI record or a legal form like Ltd or SARL. When the country is unknown, it is told to run both the UK and the French register. When the country has no national register in vante, it is told to run none and report the gap. A web result that points to the UK or France can add that register at the end. These are instructions to a model, not rules vante enforces, so read in its report which registers it chose and why. `/usage adapters` shows which ones ran in the investigation.

**Each match is a separate Organization.** A register finds companies by name, so a match can be a different company. If `org-profiler` judges one to be the subject, it proposes `same_as` for you to decide. A company search keeps the top matches and doesn't say when the register has more. If the right company is missing, raise `max_matches`.

**Officers in the French register**

- Officers who opted out of publication are left out. A sole trader who opted out is left out entirely.
- The register gives the month of birth, not the day. vante records it as `month_of_birth`.
- The register gives people no ID. vante recognises an officer on a later run by name and month of birth within one company. The same person at two companies is two Persons until you confirm a `same_as` claim.
- An officer without a month of birth is recorded again on each run. So is an organization that is an officer without a SIREN.

### Person searches

`person-profiler` searches `companies-house` and `recherche-entreprises` for officers with a person's name, to find the companies the person runs or ran. Without the `companies_house` key it uses only the French register.

**You choose who is searched.** Start a search in one of these ways:

| You have | Do |
|---|---|
| A name, in a new investigation | `vante inv new roe --seed "person:Jane Doe"` |
| A name, in a session | `/seed person:Jane Doe`, without quotes |
| A Person vante already knows, such as an officer | `/run person-profiler e5`, or `/seed e5` to make them a seed too |

`/run` starts the search at once. A new seed gives you a proposed lead to approve, unless `person-profiler` already had a lead for that Person in this investigation. `/run` works then too. A typed name always creates a new Person, so use the ID for someone vante already knows. You can also ask the lead agent, whose proposal waits for you under every policy.

**A seeded Person is searched without asking you if the [auto-approve policy](#scope-and-approval) is `passive` or `on`.** The search sends the name to the registers. To decide each time, keep the policy `off`. After `vante inv new`, an approved search starts when you open the session.

**Nobody is searched only because vante found them.** Officers from a company lookup get no `person-profiler` proposal, whatever the policy.

**The results start no work.** A name search finds mostly strangers, so vante proposes no leads for the people and companies it finds. Pick the ones worth following and start them yourself, for example with `/run org-profiler e12`, or ask the lead agent to propose them.

#### People with the same name

**Each match stays its own Person**, with the month of birth where the register gives it. A shared name never merges a match with the subject, the Person you searched for. Only a registry identifier the subject already carries does, for example when you search for an officer an earlier run recorded. That match is the subject, and its companies are added to it.

`person-profiler` is told to propose `same_as` only when more than the name supports it. That is an instruction to a model, so check the evidence yourself before you confirm the claim:

- **Month of birth.** The same one supports a match, and a different one rules it out. It isn't proof, because people with a common name can share it.
- **Address.** Compare what you know of the person with the registered office of the match's companies. French matches usually carry it. A UK person search doesn't record it, so look the company up first, for example with `/run org-profiler e12`. Many companies can share one address.
- **Company.** The match runs a company you already link to the person. The same entity ID, or the full legal name, counts; a similar name doesn't.

A rare name, a single result or the country is no evidence. Leave a match open when nothing else supports it. Confirming merges the two Persons and can't be undone. One person can have several records in a register, so more than one match can be right.

**No match proves little.** It shows only that these registers returned nobody for the name as written. French officers can opt out, and other countries aren't covered.

#### What a search returns

| | `companies-house` | `recherche-entreprises` |
|---|---|---|
| Records for each match | Every company they are or were an officer of | The one company that lists them. The same person at another company is another match. |
| Other officers of those companies | Left out | Left out |
| `max_people` counts | Search results, including organizations, which are then left out | People recorded, and companies read for each name split |
| What the total counts | Search results | Matching companies, not people |

**Write a name for the French register as `Camille Exemple` or `EXEMPLE, Camille`.** The register searches first names and family name separately, so vante has to split the name.

- Without a comma, vante takes the first names to come first and searches each **name split**, each way to divide the words into first names and a family name.
- A comma marks the family name, as Companies House writes its officers.
- `Exemple Camille` without a comma is searched with `Camille` as the family name. That usually finds nobody, or the wrong people, and vante doesn't report it as a failure.
- A single word is searched as a family name.

**`incomplete` means the register has more matches than vante read.** The result then carries a total. The French register counts companies for each name split, and vante gives the largest count, or the number of people it found if that is higher. The register stops counting at 10,000, so a total of 10,000 means at least that many. The total can also come with a `failed` or `rate_limited` result. `vante export --format json` lists the status and the total under the run's `outcomes`.

**Some French names are reported `failed`.** Results found before or beside the failure are kept.

- The register ignores some short words, so it can't find a name that contains one, and vante doesn't send it. They include the initials C, D, J, L, M, N, S, T and Y, as in `J. Exemple`, and names such as `Ma` or `Sa`. Particles such as `de` and `la` are fine.
- Other initials, as in `A. Exemple`, are searched but match only an officer registered with that initial. An empty result says little, so use the full first name.
- vante tries at most 8 name splits, so a name of ten words or more without a comma can be searched only in part.
- An answer, a company or an officer vante can't read also counts as a failure.

### Shodan

`shodan` reads InternetDB, Shodan's free lookup for IPv4 and IPv6 addresses. It sends the IP to Shodan and never contacts the address itself. It records what Shodan last saw as attributes of the IP.

| Attribute | Holds |
|---|---|
| `shodan_ports` | Open ports |
| `shodan_cpes` | Software, as CPE names |
| `shodan_hostnames` | Hostnames Shodan links to the address |
| `shodan_tags` | Shodan's tags |
| `shodan_unconfirmed_vulnerabilities` | Vulnerabilities Shodan reports |

- **The vulnerabilities aren't confirmed.** Shodan can infer them from a software version alone. Don't report a host as vulnerable because of them.
- **The hostnames can belong to strangers** who share the address or used it before. vante keeps them as an attribute, so they never become Domains or start a lead.
- **The data can be a week old or more**, because Shodan updates it weekly. A port can have opened or closed since.
- **No data doesn't mean no open ports.** Shodan may know nothing about the address.
- **Only public addresses are looked up.** vante never sends an address outside the public internet, such as `10.0.0.1`, and reports it as failed.

These are **snapshot attributes**: they describe the IP at one time, so a later `shodan` run replaces all of them, and values Shodan no longer reports disappear. A failed or rate-limited lookup keeps the earlier ones. `/entity` and the exports show when vante looked them up and the evidence they rest on.

```text
› /entity e2
e2 (ip): 1.1.1.1
Attributes:
  shodan_cpes: ['cpe:/a:cloudflare:cloudflare']
  shodan_hostnames: ['one.one.one.one', …]
  shodan_ports: [53, 80, 443, 2082, 2087, 8080]
  shodan_tags: ['pqc']
Observed by shodan at 2026-12-22T14:16:23.114158Z (v5): shodan_cpes, shodan_hostnames, shodan_ports, shodan_tags, shodan_unconfirmed_vulnerabilities
```

This example is Cloudflare's public resolver, and the hostnames left out here belong to strangers. The observed time is when vante asked, not when Shodan scanned the address. Shodan reported no vulnerabilities, so only the `Observed by` line names that attribute. Every earlier answer stays in the artifact of its adapter run.

### XposedOrNot

`xposedornot` sends the email address to XposedOrNot and records each breach that lists it as a Breach entity, linked by `exposed_in`. The breach's attributes are its year, the domain, the number of records and the kinds of data exposed, as far as XposedOrNot states them. `vante ls --type breach` lists the project's breaches, and `vante graph <e-id>` with a breach's ID shows which of the project's addresses it lists.

- **`exposed_in` proves only that XposedOrNot lists the address in that breach.** It doesn't show that the owner had an account there, because breaches include spam lists and data combined from elsewhere.
- **Finding no breach proves nothing.** XposedOrNot leaves out breaches it considers sensitive and addresses whose owners hide them.
- **No leaked records.** vante never requests or stores them. XposedOrNot's summary of pastes stays in the run's artifact.

A breach has no specialist, so it never starts a lead. A later run adds breaches and missing attributes but doesn't change the attributes a breach already has.

### Gravatar

`gravatar` looks up the profile for an email address. It sends the address's SHA-256 hash, not the address. A profile is found only under its owner's primary Gravatar address, so finding none doesn't show that the person has none.

| From the profile | Recorded as |
|---|---|
| The address has a Gravatar profile | Fact: `has_account_on` the platform `gravatar`, with the location, job title, description and other filled-in fields as attributes |
| A verified account the owner doesn't hide | Fact: `has_account_on` that platform, with the account's URL |
| The display name | Claims: the Person, and that they own the address |
| The company | Claims: the Organization, and that the Person is `employed_by` it |

The owner writes the name and company, and Gravatar checks neither, so they wait for your decision like any other claim. The other fields are the owner's words too: the fact is that the profile says so, not that it is true. Without a display name, the company stays in the artifact only. vante uses no key, so Gravatar returns at most 4 verified accounts.

Unlike Shodan's attributes, these aren't replaced by a later run. It adds what is new but keeps an earlier value, so a changed job title still shows the old one. The new answer is in that run's artifact.

`/entity` lists the accounts but not the attributes of a relation. To read the profile's fields and account URLs, run `vante graph <e-id> --json` or `vante export --format json`.

### Terms of use

Some sources restrict what you may do with their data. vante shows these terms but doesn't enforce them, so following them is your responsibility.

| Source | Terms |
|---|---|
| Shodan | Non-commercial use only without an enterprise licence from Shodan |
| XposedOrNot | Non-commercial use only without a paid licence. Credit XposedOrNot (xposedornot.com) as the source. |

Name XposedOrNot in every report that uses its breaches. `email-recon` is told to credit it, but check what you hand over. vante's manifests for `gravatar` and the company registers state no terms and no required credit. The manifests are summaries, so read a source's own terms before you rely on it.

By default, `infra-mapper` uses `shodan` for IPs and `email-recon` uses `xposedornot` for emails. You can't switch off a single adapter. If the terms rule out your use, leave its specialist out of `specialists` at the top of the project's `vante.toml`, which also turns off that specialist's other adapters. This example runs neither.

```toml
specialists = ["username-hunter", "page-reader", "org-profiler", "person-profiler"]
```

## The session

`vante open` shows the version, investigation, lead model and purpose, then each model the session may call and how its requests travel. The bottom panel holds the input and a footer with the lead model, the auto-approve policy, the session's token total and job counts.

While specialists work, a line of tabs above the input shows the lead agent and each job. With empty input, press ←/→ to open a job and follow its steps, and Esc to return to the conversation. A finished job keeps its tab until the lead agent has reported on it.

Type plain text to talk to the lead agent. You can keep typing while jobs run. During a turn, slash commands run immediately and chat messages queue for the next turn. `/help` lists them all.

| Command | Does |
|---|---|
| `/leads [state]`, `/approve <ids>`, `/dismiss <ids>` | Work the lead backlog, for example `/approve l1 l3-l5` |
| `/auto [off\|passive\|on]` | Show or change the auto-approve policy for this session |
| `/run <specialist> <ids>` | Create and approve a lead yourself, for example `/run infra-mapper e1 e3-e5` |
| `/jobs [<lead-id>]`, `/cancel <lead-id>` | Show running work or cancel a job |
| `/entity <entity-id>` | Show an entity, its relations and evidence |
| `/claims [all\|confirmed\|rejected\|<claim-id>\|<lead-id>]` | List project claims, inspect one, or list the claims a lead's specialist proposed |
| `/confirm <claim-id>` | Confirm one claim |
| `/reject <ids> [reason]` | Reject one or more claims, for example `/reject c4 c6-c9` |
| `/seed <type:value\|entity-id>` | Add a seed to this investigation |
| `/usage [models\|adapters\|<lead-id>]`, `/status` | Token and adapter usage and the investigation's state |
| `/quit` | Exit after confirming cancellation of any running jobs |

When you quit, vante prints a one-line summary and the path of the saved transcript, `investigations/<name>/transcript.txt` in your project. Every session appends its transcript there as plain text, with a dated `=== Session opened … ===` line between sessions, so you can read or share it after the session screen is gone. Configured secrets are redacted, and the model's reasoning is never saved, only how long it took.

`/graph` and `/report` are planned for M7. Until then, typing them says they aren't implemented yet. `vante graph` and `vante export --format graphml` already show the confirmed graph from the command line. See [What's planned](#whats-planned).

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

Use `/claims` to see proposed claims across the project, oldest first. Use `/claims all` for the full history or filter with `/claims confirmed` and `/claims rejected`. Use `/claims l4` to list the claims the specialist proposed in lead `l4`. It leaves out [claims from adapters](#following-an-email-across-domains).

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

## Reviewing at volume

Specialists propose claims too, so a single lead can leave many claims for you. Work through them one lead at a time.

```text
/claims l4
/claims c12
/reject c13-c17 c19 Not this person
```

`/reject` takes several IDs and ranges, as `/approve` does, and applies one reason to all of them. If the reason itself starts with an ID, put `--` before it, as in `/reject c13 -- c12 covers it`. `/confirm` takes one claim at a time, because a confirmation can merge entities.

`/run` takes the same lists and ranges of entity IDs and creates one lead for all of them. It creates none if an ID is unknown or names an entity the specialist doesn't accept.

The detail of a specialist's claim names its lead, for example `Origin: acme · lead l4`. Finish with a plain `/claims`, which also lists the claims from adapters.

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

## Following an email across domains

Specialists turn leads into collection. Each one runs its own adapters, and only on its lead's subjects.

| Specialist | Takes | Adapters |
|---|---|---|
| `email-recon` | email | user-scanner, email-domain, web-search, xposedornot, gravatar |
| `username-hunter` | username | maigret, web-search |
| `infra-mapper` | domain, IP | dns, subfinder, crtsh, rdap, shodan |
| `page-reader` | URL | archive-page, fetch-page |
| `org-profiler` | organization | gleif, companies-house, recherche-entreprises, web-search |
| `person-profiler` | person, [only if chosen](#person-searches) | companies-house, recherche-entreprises |

What an adapter records is a **fact**, backed by its evidence. The exceptions arrive as claims: maigret's medium-confidence matches, the name and company on a [Gravatar](#gravatar) profile, and a `same_as` when a registry record carries identifiers of two known entities. What a specialist infers from it, such as a candidate username from an address's local part, a person named on a team page or the registry entry it judges to be the subject's company, is a **claim** for you to decide. When a lead finishes, the transcript shows each new claim from the specialist once, in the same format as claims from chat.

**Check `/claims` for the claims from adapters.** They don't record their lead, so the transcript doesn't announce them and `/claims l<id>` doesn't list them.

Here is how a fictional case grows from one email seed.

```sh
vante inv new acme --seed email:jane@acme.com --purpose "Fictional training case"
```

1. The blackboard proposes an `email-recon` lead. Approve it. `user-scanner` records the platforms the address is registered on, `email-domain` records `acme.com`, `web-search` records result URLs, and `xposedornot` records the breaches that list it. `gravatar` records the profile's accounts and claims the name and company written there. The specialist proposes candidate usernames, such as `jane`.
2. The new domain and URLs lead to `infra-mapper` and `page-reader` proposals. `infra-mapper` maps the domain's records, subdomains, certificates and registration, and new IPs lead to another `infra-mapper` proposal, which looks up their allocations and what Shodan last saw there.
3. `page-reader` reads result pages and the archived team page and proposes, for example, `Jane Doe`, `Acme Corp` and `Jane Doe employed_by Acme Corp`, citing the capture.
4. You confirm the claims the evidence supports. Confirming starts no work. Ask the lead agent what to look at next. It can propose `username-hunter` for a confirmed username and `org-profiler` for the confirmed organization, and these leads wait for you.
5. `org-profiler` chooses the [company registers](#company-registers) to search. It records registry matches with their LEIs, company numbers, parents and officers, and proposes `same_as` between the subject and the match it judges to be the same company. Confirming it merges the two. Later runs find the merged organization again through its registry identifiers. The officers it found start no work. To search for an officer's other companies, start a [person search](#person-searches).

Under `/auto passive`, the blackboard's passive proposals run without waiting. At each step, `/leads` shows the backlog and `/claims l<id>` what a lead's specialist proposed. The result is a sourced graph across people, infrastructure and companies, the claims you decided, the ones still open and the leads you haven't run.

Some results stay deliberately weak. A handle on a platform says nothing about who uses it. maigret's low-confidence matches stay in the run's artifact. Since ICANN's 2025 Registration Data Policy, most registrant fields are redacted, and vante never guesses them. Search results record URLs but no relation to what was searched for. A breach shows that a source lists the address, not that its owner had an account. Shodan's vulnerabilities are unconfirmed.

## Scope and approval

Every lead runs a specialist whose tools are either passive (they query third-party sources) or active (they touch systems the subject owns). The **investigation scope** decides which leads may run at all ([ADR-0031](adr/0031-investigation-scope-and-lead-approval.md)):

- Every investigation starts passive by default. Only the investigation's own `investigations/<name>/vante.toml` can permit active collection, with `allow_active = true`. A project default, an environment variable, the agents and the auto-approve policy can't.
- A lead outside the scope stays proposed with a visible reason, and `/approve` and `/run` refuse it. Nothing is called.
- If a specialist's scope widens after a lead was approved, the lead is **held for review** before anything runs, including when a session resumes.

**Scope per host.** Reading a page on the subject's own web server is active, because their logs see the request. Reading the same page from the Internet Archive isn't ([ADR-0033](adr/0033-scope-per-adapter-and-subject.md)). vante decides scope per adapter and subject:

- A **subject host** is a host that equals or falls under a domain the project holds as a fact or confirmed claim, or an IP the project holds. Hosts such as a mail provider's MX target count too, so vante errs towards active.
- `fetch-page` is active for a URL on a subject host and passive for any other URL. `archive-page` is always passive.
- In a passive investigation, a `page-reader` lead on a subject host's URL reads the archived copy only. A subject left with no adapter in scope stays out of the lead, and the proposal says why.
- A passive fetch that redirects into a subject host is refused and reported, never followed.
- If you set `allow_active = true` later, or a URL's host becomes a subject host after you approved its lead, the lead is held for review.

The **auto-approve policy** decides which new proposals inside the scope run without your approval:

| Policy | Passive lead | Active lead |
|---|---|---|
| `off` (default) | You review | You review, if the scope permits it |
| `passive` | Approved | You review, if the scope permits it |
| `on` | Approved | Approved, if the scope permits it |

Set a default with `auto_approve` in the project or investigation `vante.toml`. `/auto` shows the current policy and `/auto passive` sets a session override that expires on exit. Changing policy leaves existing proposals untouched. The concurrency, depth and step limits still apply.

**Leads the lead agent proposes always wait for you**, under every policy. The policy applies only to the blackboard's proposals, which follow a fixed rule without an LLM. See [Untrusted text](#untrusted-text) for why.

Provider approvals are separate: no policy approves a provider for you (see the [provider guide](providers.md#approving-providers-for-a-project)).

## Untrusted text

Page text, search snippets, profile bios, registry names and every other free text an adapter returns were written by people vante doesn't know, possibly the subject. A page can contain instructions aimed at the model that reads it. vante labels such text as data in every prompt, but labelling is no boundary, so it limits what the text can cause instead ([ADR-0034](adr/0034-untrusted-text-and-llm-proposed-leads.md)):

- A specialist that reads it can propose claims, which only you decide.
- It can run its own adapters only on its lead's subjects. It can't approve leads, change scope or reach other entities.
- Leads the lead agent proposes wait for your approval, whatever the auto-approve policy.

A hostile page can therefore suggest work but never start it. Read a proposal's rationale before approving it, especially when it points away from your case. The lead agent's next turn is told which claims you decided since its last turn, so it can propose the step that follows.

## Usage and billing

vante records the tokens each LLM call reports. Configure billing, spending limits and alerts with the gateway, provider or API service that charges you ([ADR-0030](adr/0030-token-usage-and-external-billing.md)).

| Command | What it shows |
|---|---|
| `/usage` | Calls and input, output and total tokens by role, across sessions |
| `/usage models` | The same by endpoint, configured model and reported model |
| `/usage l1` | One lead's usage |
| `/usage adapters` | Adapter runs, their subjects, and the subjects each adapter reported failed or rate limited |
| `/status` | Cumulative usage and the project's proposed claim count |

**Adapter rate limits.** An adapter backs off and retries when a service answers that it is rate limited or briefly failing, and honours the wait the service asks for. When the limit persists it reports the subject as rate limited, and the specialist stops calling that adapter for the rest of its lead and names what it didn't cover. `/usage adapters` shows the result per adapter.

```text
› /usage adapters
 Adapter         ┃ Runs ┃ Subjects ┃ Failed ┃ Rate limited
━━━━━━━━━━━━━━━━━╇━━━━━━╇━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━
 companies-house │    2 │        2 │      0 │            1
 gleif           │    2 │        2 │      0 │            0
Failed and rate limited count subjects an adapter reported so at least once. Runs that failed as a whole stored nothing and aren't counted.
```

**Set limits where you pay.** vante counts usage but sets no budget of its own. Set a limit and an alert in the dashboard of each service that charges you.

| Service | What to set |
|---|---|
| Your LLM provider or gateway | A monthly spending limit and an alert well below it. Specialists make many more model calls than chat alone. |
| A proxy service billed by traffic, if your egress profile uses one | A traffic cap |
| Paid search engines you enable inside SearXNG | That engine's own limit. SearXNG's default engines need no account. |

For non-commercial use, no source in this guide needs a paid plan; for commercial use, see [Terms of use](#terms-of-use). Some limit how much you can ask.

| Source | Limit |
|---|---|
| Companies House | 600 requests per 5 minutes per key |
| GLEIF | 60 a minute |
| French register (`recherche-entreprises`) | 7 a second from one IP address |
| Gravatar | 100 an hour |
| XposedOrNot | 2 a second, 25 an hour and 100 a day from one IP address |
| Shodan InternetDB | None published |

vante spaces its requests to keep to GLEIF's limit, the French register's limit and XposedOrNot's limit per second. It doesn't wait out an hourly or daily limit; the address is reported as rate limited instead. If you keep going over XposedOrNot's limits, it blocks you for a day, and vante reports that as rate limited too. vante doesn't remember a limit between leads, so wait an hour, or a day if XposedOrNot still refuses, before you run those addresses again.

Usage is per investigation. When a provider reports no counts, vante shows `unknown` rather than zero and marks totals that leave them out as `(partial)`. Older records without an endpoint appear under `unknown endpoint`. The footer shows only this session's total.

**Upgrading from an earlier `main`.** A config that still has a `[pricing]` table, or `VANTE_PRICING__*` variables, now fails to load with a message telling you to remove it. Your recorded usage is kept.

## When something goes wrong

In a session, vante shows an unexpected error as one short message and carries on. So does `vante init` when the setup it offers fails, and an adapter run that fails is reported the same way. The details, with the traceback, go to the **error log** at `~/.local/state/vante/vante.log`, or `$XDG_STATE_HOME/vante/vante.log` if you set that variable. The file appears with the first error. A command that stops on an unexpected error prints the traceback in the terminal instead. Look at the newest entries with:

```sh
tail -n 60 ~/.local/state/vante/vante.log
```

The log stays on your machine and outside your projects, and only your user can read it. At 1 MB it becomes `vante.log.1`, and vante keeps two such backups. You can delete them at any time.

Configured secrets are redacted, but an error can quote case data, such as a domain or a file path. Read an entry before you paste it into a bug report.

## What's planned

These work on `main` today: projects and investigations, sessions with the lead agent, claims and merges, leads and scope, every adapter and specialist in this guide, `/usage adapters`, `vante graph` and `vante export`.

A German register isn't built, because it isn't confirmed that the source considered for it allows storing results. M7 adds interactive graph exploration (`/graph`) and the report agent (`/report`). Until then, both commands only say they are planned. Have I Been Pwned is out for now, because its email lookups need a paid key. JavaScript rendering and PDF text extraction aren't planned yet. OpenCorporates is out, because its free tier is too small and its share-alike licence doesn't fit a private investigation.

## Working offline

You can use the following commands without a provider or model.

- `vante ls`, `vante ls claims [--status …]`, `vante ls evidence`, `vante graph`, `vante export`, `vante doctor` (without `--test-llm`), `vante providers list`.
- A session opened with no lead model shows `no lead model` in its header. You can still list, inspect, confirm and reject claims, and use `/usage` and `/status`. Chat turns and specialist work need a model.
