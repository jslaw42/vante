-- Record the investigation that proposed each claim, apart from the investigations
-- that supplied its evidence. Claims stored before this was tracked keep a NULL
-- origin, which reads as unknown.
ALTER TABLE claims ADD COLUMN originating_investigation_id INTEGER REFERENCES investigations (id);

-- A key the proposer chose for one proposal, such as a tool call ID. Proposing
-- again with the same key in the same investigation returns the original claim,
-- whatever has been decided since.
CREATE TABLE claim_proposals (
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    key TEXT NOT NULL CHECK (length(key) > 0),
    claim_id INTEGER NOT NULL REFERENCES claims (id),
    PRIMARY KEY (investigation_id, key)
) STRICT, WITHOUT ROWID;
