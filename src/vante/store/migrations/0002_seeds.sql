-- Seeds: the typed starting entities the analyst gave an investigation (design §3).
-- The entity itself is project-level; this links it to the investigation it seeds.
-- Rows are kept in the order the seeds were added.

CREATE TABLE seeds (
    id INTEGER PRIMARY KEY,
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    UNIQUE (investigation_id, entity_id)
) STRICT;

CREATE INDEX seeds_entity ON seeds (entity_id);
