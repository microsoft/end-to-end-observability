CREATE TABLE WatchOutputPolicies (
    watch_id TEXT PRIMARY KEY, identity_hash TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body))
);
CREATE TABLE WatchOutputRuns (
    watch_id TEXT NOT NULL, run_key TEXT NOT NULL, run_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)), PRIMARY KEY(watch_id,run_key),
    FOREIGN KEY(watch_id) REFERENCES WatchOutputPolicies(watch_id)
);
CREATE TABLE WatchOutputCases (
    watch_id TEXT NOT NULL, case_id TEXT NOT NULL, run_key TEXT NOT NULL, run_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)), body_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,case_id),
    FOREIGN KEY(watch_id,run_key) REFERENCES WatchOutputRuns(watch_id,run_key)
);
CREATE INDEX IX_WatchOutputCases_Run ON WatchOutputCases(watch_id,run_id,case_id);
CREATE TABLE WatchOutputRevisions (
    watch_id TEXT NOT NULL, case_id TEXT NOT NULL, revision_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK(sequence>0), body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL, PRIMARY KEY(watch_id,case_id,revision_id),
    UNIQUE(watch_id,case_id,sequence),
    FOREIGN KEY(watch_id,case_id) REFERENCES WatchOutputCases(watch_id,case_id)
);
CREATE TABLE WatchOutputPreviews (
    watch_id TEXT NOT NULL, preview_id TEXT NOT NULL, case_id TEXT NOT NULL,
    revision_id TEXT NOT NULL, body TEXT NOT NULL CHECK(json_valid(body)), body_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,preview_id), UNIQUE(watch_id,case_id,revision_id),
    FOREIGN KEY(watch_id,case_id,revision_id) REFERENCES WatchOutputRevisions(watch_id,case_id,revision_id)
);
CREATE INDEX IX_WatchOutputPreviews_Case ON WatchOutputPreviews(watch_id,case_id,preview_id);
