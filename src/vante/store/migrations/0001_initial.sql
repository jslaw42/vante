-- The knowledge base: investigations, evidence, entities and the links between them.
-- IDs are INTEGER PRIMARY KEYs; the store shows them as vante IDs (e42, v103, c7).
-- Timestamps are ISO 8601 text in UTC. Attributes are JSON objects as text.

CREATE TABLE investigations (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
) STRICT;

-- Every entity and relation rests on evidence (ADR-0003). One table holds every
-- kind; the columns of the other kinds are NULL.
CREATE TABLE evidence (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('adapter_run', 'analyst_input')),
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    recorded_at TEXT NOT NULL,
    -- analyst_input
    description TEXT,
    -- adapter_run (ADR-0016)
    adapter TEXT,
    adapter_version TEXT,
    contract_version TEXT,
    image_digest TEXT,
    command TEXT,
    started_at TEXT,
    ended_at TEXT,
    egress TEXT,
    endpoint TEXT,
    exit_status INTEGER,
    CHECK (kind != 'analyst_input' OR description IS NOT NULL),
    CHECK (
        kind != 'adapter_run' OR (
            adapter IS NOT NULL AND adapter_version IS NOT NULL
            AND contract_version IS NOT NULL AND command IS NOT NULL
            AND started_at IS NOT NULL AND ended_at IS NOT NULL
            AND egress IS NOT NULL AND exit_status IS NOT NULL
        )
    )
) STRICT;

-- The artifacts an adapter run captured, by content hash (artifacts/<sha256>).
CREATE TABLE evidence_artifacts (
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    media_type TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (evidence_id, sha256)
) STRICT, WITHOUT ROWID;

CREATE INDEX evidence_artifacts_sha256 ON evidence_artifacts (sha256);

CREATE TABLE entities (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    value TEXT NOT NULL,
    normalized_key TEXT,
    attributes TEXT NOT NULL CHECK (json_type(attributes) = 'object'),
    -- Set when a confirmed same_as claim merged this entity away: the ID now
    -- redirects to the surviving entity. Always one hop; merges re-point chains.
    merged_into INTEGER REFERENCES entities (id),
    CHECK (merged_into IS NULL OR normalized_key IS NULL)
) STRICT;

CREATE INDEX entities_merged_into ON entities (merged_into) WHERE merged_into IS NOT NULL;

-- The automatic merge (ADR-0017): one entity per normalized hard identifier.
CREATE UNIQUE INDEX entities_identity ON entities (type, normalized_key)
WHERE normalized_key IS NOT NULL;

CREATE TABLE entity_evidence (
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    PRIMARY KEY (entity_id, evidence_id)
) STRICT, WITHOUT ROWID;

-- A directed, typed link. Re-asserting one adds evidence instead of a duplicate.
CREATE TABLE relations (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL,
    source_id INTEGER NOT NULL REFERENCES entities (id),
    target_id INTEGER NOT NULL REFERENCES entities (id),
    attributes TEXT NOT NULL CHECK (json_type(attributes) = 'object'),
    UNIQUE (type, source_id, target_id)
) STRICT;

CREATE INDEX relations_target ON relations (target_id);

CREATE TABLE relation_evidence (
    relation_id INTEGER NOT NULL REFERENCES relations (id),
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    PRIMARY KEY (relation_id, evidence_id)
) STRICT, WITHOUT ROWID;

-- An inference that becomes a fact only when the analyst confirms it (ADR-0003).
-- A claim asserts an entity (type, value) or a relation (type and two endpoints,
-- each an entity or an entity claim). Confirming it records the fact it became.
CREATE TABLE claims (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('proposed', 'confirmed', 'rejected')),
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    rationale TEXT NOT NULL,
    proposed_at TEXT NOT NULL,
    decided_at TEXT,
    asserts TEXT NOT NULL CHECK (asserts IN ('entity', 'relation')),
    type TEXT NOT NULL,
    value TEXT,
    attributes TEXT NOT NULL CHECK (json_type(attributes) = 'object'),
    source_entity_id INTEGER REFERENCES entities (id),
    source_claim_id INTEGER REFERENCES claims (id),
    target_entity_id INTEGER REFERENCES entities (id),
    target_claim_id INTEGER REFERENCES claims (id),
    entity_id INTEGER REFERENCES entities (id),
    relation_id INTEGER REFERENCES relations (id),
    CHECK (asserts != 'entity' OR value IS NOT NULL),
    CHECK (
        asserts != 'relation' OR (
            (source_entity_id IS NULL) != (source_claim_id IS NULL)
            AND (target_entity_id IS NULL) != (target_claim_id IS NULL)
        )
    ),
    CHECK ((status = 'proposed') = (decided_at IS NULL))
) STRICT;

CREATE INDEX claims_status ON claims (status);

CREATE TABLE claim_evidence (
    claim_id INTEGER NOT NULL REFERENCES claims (id),
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    PRIMARY KEY (claim_id, evidence_id)
) STRICT, WITHOUT ROWID;
