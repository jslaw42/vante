-- Attribute snapshots: the newest answer each adapter gave for an entity's snapshot
-- attributes (ADR-0039), kept apart from the entity's other attributes so it can be replaced
-- as a set. `names` are the attributes the run answered for; one missing from `attributes`
-- had no value then. The evidence, an adapter run, says when that was.
CREATE TABLE attribute_snapshots (
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    adapter TEXT NOT NULL,
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    names TEXT NOT NULL CHECK (json_type(names) = 'array'),
    attributes TEXT NOT NULL CHECK (json_type(attributes) = 'object'),
    PRIMARY KEY (entity_id, adapter)
) STRICT, WITHOUT ROWID;
