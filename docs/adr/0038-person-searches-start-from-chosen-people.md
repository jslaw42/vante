# Person searches start from people someone chose

This amends ADR-0023 and ADR-0024. The blackboard proposes a lead for every new entity a specialist accepts, and the auto-approve policy can start it. For people that would run away. One company lookup records every director and auditor, each of them would be searched, and each search would add companies that bring more directors. Most of these people have nothing to do with the investigation.

**`person-profiler` starts only from chosen people.** The blackboard proposes it for a Person seed, and never for a Person that an adapter found. The analyst and the lead agent can propose it for any Person, and the lead agent's proposals wait for the analyst (ADR-0034).

**Its results propose nothing.** A name search returns namesakes, so most companies it finds belong to strangers. When a `person-profiler` lead finishes, the blackboard proposes no leads for its new entities. The analyst or the lead agent picks the ones worth following.

Both are declared in the specialist's front matter, so the blackboard's rule stays free of specialist names.

## Considered Options

- Rely on `blackboard.max_depth`: with the default of 2, one company still reaches every director's other companies.
- Let the auto-approve policy skip these leads: nothing would start alone, but the backlog would fill with strangers.
- Restrict only the start: a search for a common name would still propose `org-profiler` for up to 10 strangers' companies per register.
