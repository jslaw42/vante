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
