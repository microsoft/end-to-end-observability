CREATE TABLE IF NOT EXISTS WatchPolicies (
    watch_id TEXT PRIMARY KEY, identity_hash TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS WatchIntervals (
    interval_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES WatchPolicies(watch_id),
    lane TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL,
    state TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS IX_WatchIntervals_pending ON WatchIntervals(watch_id,state,lane,start_at);
CREATE TABLE IF NOT EXISTS WatchReceipts (
    receipt_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES WatchPolicies(watch_id),
    interval_id TEXT NOT NULL REFERENCES WatchIntervals(interval_id), body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS WatchEvents (
    watch_id TEXT NOT NULL REFERENCES WatchPolicies(watch_id), event_key TEXT NOT NULL,
    source_hash TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(watch_id,event_key,source_hash)
);
CREATE TABLE IF NOT EXISTS WatchRuns (
    watch_id TEXT NOT NULL REFERENCES WatchPolicies(watch_id), run_key TEXT NOT NULL,
    last_capture TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(watch_id,run_key)
);
CREATE INDEX IF NOT EXISTS IX_WatchRuns_capture ON WatchRuns(watch_id,last_capture);
