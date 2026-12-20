-- Record the model the provider reports next to the configured one and the endpoint the call
-- went to, and store a token count the provider doesn't report as NULL (unknown) instead of
-- zero.

CREATE TABLE usage_new (
    id INTEGER PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    investigation_id INTEGER NOT NULL REFERENCES investigations (id),
    lead_id INTEGER REFERENCES leads (id),
    role TEXT NOT NULL,
    model TEXT NOT NULL,
    returned_model TEXT,
    endpoint TEXT,
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0)
) STRICT;

INSERT INTO usage_new (
    id, recorded_at, investigation_id, lead_id, role, model, input_tokens, output_tokens
)
SELECT id, recorded_at, investigation_id, lead_id, role, model, input_tokens, output_tokens
FROM usage;

DROP TABLE usage;
ALTER TABLE usage_new RENAME TO usage;

CREATE INDEX usage_investigation ON usage (investigation_id, id);
CREATE INDEX usage_lead ON usage (lead_id) WHERE lead_id IS NOT NULL;
