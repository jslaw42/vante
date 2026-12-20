# Entity identity is a unique normalized key; vocabularies are closed

Each entity type with a hard identifier (Email, Domain, IP, Netblock/ASN, Certificate, URL, Phone, Account, Username) has a unique `(type, normalized_key)` in the store. Ingesting an entity that already exists adds evidence to the existing row, and that upsert *is* the automatic merge of ADR-0008, enforced by the database instead of merge code. Soft types (Person, Organization, Location, Document) always create a new entity. They are merged only when the analyst confirms a `same_as` claim, and the merged-away ID stays as a redirect to the surviving entity so that earlier citations still resolve. `same_as` is only ever valid inside a claim, and only between two soft-type entities of the same type. Hard-identifier entities are never merged by a claim: two Accounts run by the same human stay two Accounts, and the claim is that one Person `owns` both.

A Username is a bare handle without a platform, because handles are enumerated across platforms. An Account is one platform's account, keyed by platform plus account ID.

Relation types are a closed enum with an allowed set of `(source type, target type)` pairs that ingest checks. The enum and its pairs are defined once, in the schema code (ADR-0016), not copied here. Free-form relation names drift (`resolves_to`, `resolvesTo`, `A_record`), and graph queries and exports depend on a closed vocabulary. ADR-0011 already keeps the schema closed in v1.

Entities, evidence, claims and leads get per-project integer IDs, shown with a kind prefix (`e42`, `v103`, `c7`, `l12`). The analyst types them in the session and reports cite them, so they must be short, and they only need to be unique within one project's store (ADR-0004).

## Considered Options

- Merge code that searches for duplicates after inserting: duplicates can then exist in between, and the code can drift from the normalization rules.
- ULIDs or content hashes as IDs: globally unique, but painful to type in `/approve` or to cite in a report.

## Amendment (2026-12-20) — Review the merge before confirmation

A `same_as` decision requires the analyst to approve a merge preview. Before any write, recompute the preview inside the decision transaction. Refuse a missing, mismatched or stale preview. A background change to either entity or its relations can change the evidence or identity links that would be combined. In that case the analyst must see the current effects before deciding again.

## Amendment (2026-12-20) — Platforms

[ADR-0032](0032-platforms-and-north-star-relations.md) adds Platform as a hard type and extends the relation vocabulary for the north-star pivots.
