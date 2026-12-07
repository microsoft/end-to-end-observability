CREATE TABLE IF NOT EXISTS WatchReactivePolicies (
    watch_id TEXT PRIMARY KEY, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS WatchReactiveDecisions (
    decision_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL, case_id TEXT NOT NULL,
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS WatchReactiveInvestigations (
    investigation_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL, case_id TEXT NOT NULL,
    activation_id TEXT NOT NULL, created_at TEXT NOT NULL, lease_until TEXT NOT NULL,
    state TEXT NOT NULL, body TEXT NOT NULL, body_sha256 TEXT NOT NULL, candidate_body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS IX_WatchReactiveInvestigations_Watch
    ON WatchReactiveInvestigations(watch_id,investigation_id);
CREATE INDEX IF NOT EXISTS IX_WatchReactiveInvestigations_Activation
    ON WatchReactiveInvestigations(activation_id,created_at);
CREATE INDEX IF NOT EXISTS IX_WatchReactiveInvestigations_Time
    ON WatchReactiveInvestigations(created_at);
CREATE TABLE IF NOT EXISTS WatchReactiveStages (
    stage_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    UNIQUE(investigation_id,sequence),
    FOREIGN KEY(investigation_id) REFERENCES WatchReactiveInvestigations(investigation_id)
);
CREATE TABLE IF NOT EXISTS WatchReactiveCalls (
    call_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    FOREIGN KEY(investigation_id) REFERENCES WatchReactiveInvestigations(investigation_id)
);
CREATE TRIGGER IF NOT EXISTS WatchReactiveDecisions_no_update BEFORE UPDATE ON WatchReactiveDecisions
BEGIN SELECT RAISE(ABORT, 'reactive decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveDecisions_no_delete BEFORE DELETE ON WatchReactiveDecisions
BEGIN SELECT RAISE(ABORT, 'reactive decisions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveStages_no_update BEFORE UPDATE ON WatchReactiveStages
BEGIN SELECT RAISE(ABORT, 'reactive stages are immutable'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveStages_no_delete BEFORE DELETE ON WatchReactiveStages
BEGIN SELECT RAISE(ABORT, 'reactive stages are immutable'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveInvestigations_candidate_immutable
BEFORE UPDATE OF candidate_body,investigation_id,watch_id,case_id,activation_id,created_at,lease_until
ON WatchReactiveInvestigations
BEGIN SELECT RAISE(ABORT, 'reactive candidate and claim identity are immutable'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveInvestigations_no_delete BEFORE DELETE ON WatchReactiveInvestigations
BEGIN SELECT RAISE(ABORT, 'reactive investigations cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS WatchReactiveCalls_no_delete BEFORE DELETE ON WatchReactiveCalls
BEGIN SELECT RAISE(ABORT, 'reactive call intent cannot be deleted'); END;
