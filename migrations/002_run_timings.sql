-- Per-stage timings for a run, as JSON, so slow runs can be compared later.
ALTER TABLE runs ADD COLUMN timings TEXT;
