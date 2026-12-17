-- Leads, append-only audit log, investigation purpose and brief, and LLM usage
-- (ADR-0001 amendment, ADR-0007 amendment, ADR-0022, ADR-0023).

ALTER TABLE investigations ADD COLUMN purpose TEXT NOT NULL DEFAULT '';
ALTER TABLE investigations ADD COLUMN brief TEXT;
ALTER TABLE investigations ADD COLUMN brief_updated_at TEXT;

CREATE TABLE leads (
    id INTEGER PRIMARY KEY,
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    specialist TEXT NOT NULL,
    rationale TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('passive', 'active')),
    proposed_by TEXT NOT NULL CHECK (proposed_by IN ('blackboard', 'lead_agent', 'analyst')),
    depth INTEGER NOT NULL CHECK (depth >= 0),
    state TEXT NOT NULL CHECK (
        state IN ('proposed', 'approved', 'running', 'done', 'failed', 'dismissed')
    ),
    estimated_cost_usd REAL CHECK (estimated_cost_usd IS NULL OR estimated_cost_usd >= 0),
    result_summary TEXT,
    error TEXT,
    reported_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
) STRICT;

CREATE INDEX leads_investigation_state ON leads (investigation_id, state, id);

-- Links a lead to its subject entities, preserving the order they were given.
CREATE TABLE lead_subjects (
    lead_id INTEGER NOT NULL REFERENCES leads (id),
    entity_id INTEGER NOT NULL REFERENCES entities (id),
    position INTEGER NOT NULL,
    PRIMARY KEY (lead_id, entity_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX lead_subjects_entity ON lead_subjects (entity_id);

-- Links a lead to the evidence records of the adapter runs it produced.
CREATE TABLE lead_runs (
    lead_id INTEGER NOT NULL REFERENCES leads (id),
    evidence_id INTEGER NOT NULL REFERENCES evidence (id),
    PRIMARY KEY (lead_id, evidence_id)
) STRICT, WITHOUT ROWID;

CREATE INDEX lead_runs_evidence ON lead_runs (evidence_id);

-- Append-only record of who did what in a project and when (ADR-0001).
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    actor TEXT NOT NULL CHECK (
        actor IN ('analyst', 'auto_approve', 'lead_agent', 'blackboard', 'system')
    ),
    action TEXT NOT NULL,
    subject_id TEXT,
    details TEXT NOT NULL CHECK (json_type(details) = 'object')
) STRICT;

CREATE INDEX audit_log_investigation ON audit_log (investigation_id, id);

-- REPLACE can bypass delete triggers when recursive_triggers is off.
CREATE TRIGGER audit_log_no_replace
BEFORE INSERT ON audit_log
WHEN EXISTS (SELECT 1 FROM audit_log WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

-- Token counts for each LLM call, per investigation, role and optional lead.
CREATE TABLE usage (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    lead_id INTEGER REFERENCES leads (id),
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL CHECK (input_tokens >= 0),
    output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0)
) STRICT;

CREATE INDEX usage_investigation ON usage (investigation_id, id);
CREATE INDEX usage_lead ON usage (lead_id) WHERE lead_id IS NOT NULL;
