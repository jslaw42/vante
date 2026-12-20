-- The same registry value may identify a Person and an Organization independently.
CREATE TABLE registry_identifiers (
    type TEXT NOT NULL,
    identifier TEXT NOT NULL,
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    PRIMARY KEY (type, identifier)
) STRICT, WITHOUT ROWID;

CREATE INDEX registry_by_entity ON registry_identifiers (entity_id);

ALTER TABLE evidence ADD COLUMN outcomes TEXT NOT NULL DEFAULT '[]';
