-- Allow project-level audit entries not tied to one investigation (e.g. crash cleanup).

CREATE TABLE audit_log_new (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    investigation_id INTEGER REFERENCES investigations (id),
    actor TEXT NOT NULL CHECK (
        actor IN ('analyst', 'auto_approve', 'lead_agent', 'blackboard', 'system')
    ),
    action TEXT NOT NULL,
    subject_id TEXT,
    details TEXT NOT NULL CHECK (json_type(details) = 'object')
) STRICT;

INSERT INTO audit_log_new (id, recorded_at, investigation_id, actor, action, subject_id, details)
SELECT id, recorded_at, investigation_id, actor, action, subject_id, details
FROM audit_log;

DROP TABLE audit_log;
ALTER TABLE audit_log_new RENAME TO audit_log;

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
