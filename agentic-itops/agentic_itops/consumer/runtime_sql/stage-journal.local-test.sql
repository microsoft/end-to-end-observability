CREATE TABLE IF NOT EXISTS consumer_stage_events (
    workflow_id TEXT NOT NULL REFERENCES consumer_application_runs(workflow_id),
    sequence INTEGER NOT NULL CHECK (sequence BETWEEN 1 AND 512),
    stage_attempt_id TEXT NOT NULL CHECK (length(stage_attempt_id)=32),
    event_kind TEXT NOT NULL CHECK (event_kind IN (
        'stage_started','invocation_intent','provider_returned','stage_validated','stage_failed','workflow_failed')),
    invocation_id TEXT CHECK (invocation_id IS NULL OR length(invocation_id)=32),
    fencing_token INTEGER NOT NULL CHECK (fencing_token > 0),
    metadata_json TEXT NOT NULL CHECK (json_valid(metadata_json) AND length(metadata_json)<=8000),
    created_at TEXT NOT NULL,
    PRIMARY KEY (workflow_id,sequence)
);
-- batch
CREATE TRIGGER IF NOT EXISTS consumer_stage_events_no_update
BEFORE UPDATE ON consumer_stage_events BEGIN
    SELECT RAISE(ABORT, 'Stage journal is append-only');
END;
-- batch
CREATE TRIGGER IF NOT EXISTS consumer_stage_events_no_delete
BEFORE DELETE ON consumer_stage_events BEGIN
    SELECT RAISE(ABORT, 'Stage journal is append-only');
END;
