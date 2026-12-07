CREATE TABLE WatchAgentPolicies (
    watch_id TEXT PRIMARY KEY, identity_hash TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE WatchAgentRuns (
    watch_id TEXT NOT NULL REFERENCES WatchAgentPolicies(watch_id),
    run_key TEXT NOT NULL, run_id TEXT NOT NULL, body TEXT NOT NULL,
    PRIMARY KEY(watch_id,run_key), UNIQUE(watch_id,run_id)
);
CREATE TABLE WatchAgentReviews (
    review_id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES WatchAgentPolicies(watch_id),
    run_key TEXT NOT NULL, revision_id TEXT NOT NULL, profile_identity TEXT NOT NULL,
    admitted_at TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL,
    UNIQUE(watch_id,run_key,revision_id,profile_identity)
);
CREATE INDEX IX_WatchAgentReviews_rate ON WatchAgentReviews(watch_id,admitted_at);
CREATE INDEX IX_WatchAgentReviews_recovery ON WatchAgentReviews(watch_id,state,admitted_at,review_id);
CREATE INDEX IX_WatchAgentReviews_history ON WatchAgentReviews(watch_id,run_key,admitted_at DESC,review_id);
CREATE TABLE WatchAgentContexts (
    review_id TEXT PRIMARY KEY REFERENCES WatchAgentReviews(review_id),
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL
);
CREATE TABLE WatchAgentEvents (
    review_id TEXT NOT NULL REFERENCES WatchAgentReviews(review_id), sequence INTEGER NOT NULL,
    event_id TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    PRIMARY KEY(review_id,sequence), UNIQUE(review_id,event_id)
);
CREATE TABLE WatchAgentAssessments (
    review_id TEXT PRIMARY KEY REFERENCES WatchAgentReviews(review_id),
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL
);
CREATE TRIGGER WatchAgentContexts_no_update BEFORE UPDATE ON WatchAgentContexts BEGIN SELECT RAISE(ABORT,'immutable agent context'); END;
CREATE TRIGGER WatchAgentContexts_no_delete BEFORE DELETE ON WatchAgentContexts BEGIN SELECT RAISE(ABORT,'immutable agent context'); END;
CREATE TRIGGER WatchAgentEvents_no_update BEFORE UPDATE ON WatchAgentEvents BEGIN SELECT RAISE(ABORT,'immutable agent event'); END;
CREATE TRIGGER WatchAgentEvents_no_delete BEFORE DELETE ON WatchAgentEvents BEGIN SELECT RAISE(ABORT,'immutable agent event'); END;
CREATE TRIGGER WatchAgentAssessments_no_update BEFORE UPDATE ON WatchAgentAssessments BEGIN SELECT RAISE(ABORT,'immutable agent assessment'); END;
CREATE TRIGGER WatchAgentAssessments_no_delete BEFORE DELETE ON WatchAgentAssessments BEGIN SELECT RAISE(ABORT,'immutable agent assessment'); END;
