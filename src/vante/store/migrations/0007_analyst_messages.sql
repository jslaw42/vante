-- The analyst input that stores one chat message, under a key the caller chose for
-- that message, such as its ID in the lead agent's thread. Every claim the message
-- supports cites the same evidence, however often the proposal is retried.
CREATE TABLE analyst_messages (
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    key TEXT NOT NULL CHECK (length(key) > 0),
    evidence_id INTEGER NOT NULL UNIQUE REFERENCES evidence (id),
    PRIMARY KEY (investigation_id, key)
) STRICT, WITHOUT ROWID;
