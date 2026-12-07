-- Deployment/test bootstrap only. CREATE without IF NOT EXISTS rejects adoption.
CREATE TABLE WatchAnalysisPolicies (
    watch_id TEXT PRIMARY KEY, identity_hash TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE WatchAnalysisEvidence (
    watch_id TEXT NOT NULL REFERENCES WatchAnalysisPolicies(watch_id),
    event_key TEXT NOT NULL, source_hash TEXT NOT NULL, run_key TEXT NOT NULL, receipt_id TEXT NOT NULL,
    body TEXT NOT NULL, PRIMARY KEY(watch_id,event_key,source_hash)
);
CREATE INDEX IX_WatchAnalysisEvidence_run
    ON WatchAnalysisEvidence(watch_id,run_key,event_key,source_hash);
CREATE TABLE WatchAnalysisRuns (
    watch_id TEXT NOT NULL REFERENCES WatchAnalysisPolicies(watch_id),
    run_key TEXT NOT NULL, run_id TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(watch_id,run_key)
);
CREATE UNIQUE INDEX IX_WatchAnalysisRuns_id ON WatchAnalysisRuns(watch_id,run_id);
CREATE TABLE WatchAnalysisSnapshots (
    snapshot_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES WatchAnalysisPolicies(watch_id),
    run_key TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE WatchAnalysisRevisions (
    revision_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES WatchAnalysisPolicies(watch_id),
    run_key TEXT NOT NULL, sequence INTEGER NOT NULL,
    snapshot_id TEXT NOT NULL REFERENCES WatchAnalysisSnapshots(snapshot_id), body TEXT NOT NULL,
    UNIQUE(watch_id,run_key,sequence)
);
CREATE INDEX IX_WatchAnalysisRevisions_history
    ON WatchAnalysisRevisions(watch_id,run_key,sequence DESC);
