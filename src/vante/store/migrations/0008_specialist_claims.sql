ALTER TABLE claims ADD COLUMN originating_lead_id INTEGER REFERENCES leads (id);
ALTER TABLE claims ADD COLUMN notice_pending INTEGER NOT NULL DEFAULT 0;
CREATE INDEX pending_claim_notices ON claims (originating_lead_id) WHERE notice_pending = 1;
