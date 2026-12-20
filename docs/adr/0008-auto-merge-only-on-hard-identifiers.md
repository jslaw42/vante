# Auto-merge only on normalized hard identifiers

Entities are merged automatically only when their normalized hard identifiers match (email, domain, IP, platform plus account ID). Soft identity matches (person ↔ person, "the same human behind these two accounts") are stored as claims for the analyst to confirm. A single wrong identity merge silently spreads through every later pivot, so the convenience of automatic soft merging isn't worth it.

## Amendment (2026-12-20) — Registry identifiers

Registry identifiers on Persons and Organizations, such as an LEI, count as hard identifiers for this rule ([ADR-0035](0035-registry-identifiers-on-soft-entities.md)).
