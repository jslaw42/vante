# Soft entities can carry registry identifiers that merge them

This amends ADR-0008 and ADR-0017. A soft entity (Person, Organization) has no normalized key, so ingest creates a new one each time. That is right for a name, which many people share. It is wrong for a registry record. Every `rdap` run on an IP in one allocation, and every `gleif` run, would otherwise add another "Cloudflare, Inc." and leave the analyst a `same_as` claim for each.

**Registry identifiers.** An entity record for a Person or Organization may carry identifiers from a closed set of schemes, each with its own normalization. Each scheme names one authority's identifier for one thing:

| Scheme | Identifies |
|---|---|
| `lei` | A legal entity, by its ISO 17442 LEI |
| `gb-coh` | A UK company, by its Companies House number |
| `gb-coh-officer` | An officer, by their Companies House officer ID |
| `rir-org` | A regional internet registry's organization, as `<rir>:<handle>` |

An identifier is a hard identifier for its entity type. Ingest reuses the one existing entity of that type that holds any of the record's identifiers and adds the record's other identifiers to it. That is an automatic merge on an authoritative identifier, as ADR-0008 allows. When a record's identifiers belong to two or more different entities, ingest attaches the evidence to the oldest of them and records a `same_as` claim for the rest, citing the run. One registry's link is not enough to merge entities that other evidence may distinguish. Confirming a `same_as` gives the survivor every identifier of both.

The name remains a soft value. Two entities with equal names and no shared identifier stay apart. An analyst's claim gets no identifier unless a registry record supplies one. A new scheme needs an amendment to this ADR.

## Considered Options

- Leave registry records as plain soft entities: correct, but the analyst would confirm hundreds of obvious `same_as` claims.
- Make Organization a hard type keyed by name: false merges of unrelated companies with equal names.
- Use attributes and match on them in ingest: identity would hide in free-form data, and attributes aren't validated or unique.

## Amendment (2026-12-22): French and German registers

| Scheme | Identifies |
|---|---|
| `fr-siren` | A French company or other legal unit, by its nine-digit SIREN |
| `fr-officer` | A person who is an officer of one French company, as `<siren>:<name>:<month of birth>` |
| `de-register` | An entry in a German register, by register type, court and number, such as `HRB-F1103-267645` |

`fr-officer` is an exception to the rule that a scheme names an authority's own identifier. The French register gives people none, so every rerun would create the same officers again. Name and month of birth within one company are enough to recognise the same record. They aren't enough across companies, so the SIREN is part of the identifier, and linking one person's roles at two companies takes a `same_as` claim. The name is normalized for case, accents and spacing. An officer without a month of birth gets no identifier.

`de-register` names the court by its code in the justice system's court list (XJustiz `GDS.Gerichte`), without the letter some codes add for the register department. A register number keeps a suffix that names a former court, such as `HRB-X1112-18394FL`, because courts that took over other registers reuse numbers. The suffix is dropped only for Berlin and Brandenburg courts, where it carries no information. When GLEIF omits the suffix at a court that needs one, the company gets no `de-register` identifier.

OpenRegister gives representatives an ID too. It becomes a scheme only once its stability is confirmed.
