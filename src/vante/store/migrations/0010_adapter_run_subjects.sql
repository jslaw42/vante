-- The input entities of each adapter run, as a JSON array of entity IDs such as "e42".
-- Runs recorded before this column existed keep an empty array: their subjects are unknown.
ALTER TABLE evidence ADD COLUMN subjects TEXT NOT NULL DEFAULT '[]';
