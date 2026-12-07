CREATE TABLE WatchRecipePlans (
    plan_id TEXT PRIMARY KEY, scope_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL, body TEXT NOT NULL
);
CREATE INDEX IX_WatchRecipePlans_scope ON WatchRecipePlans(scope_sha256,created_at,plan_id);
CREATE TABLE WatchRecipeJobs (
    job_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES WatchRecipePlans(plan_id),
    ordinal INTEGER NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL,
    UNIQUE(plan_id,ordinal)
);
CREATE INDEX IX_WatchRecipeJobs_claim ON WatchRecipeJobs(plan_id,state,ordinal);
CREATE TABLE WatchRecipeEvents (
    job_id TEXT NOT NULL REFERENCES WatchRecipeJobs(job_id),
    sequence INTEGER NOT NULL, event_id TEXT NOT NULL, kind TEXT NOT NULL,
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL,
    PRIMARY KEY(job_id,sequence), UNIQUE(job_id,event_id)
);
CREATE TABLE WatchRecipeApprovals (
    approval_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL UNIQUE REFERENCES WatchRecipePlans(plan_id),
    body TEXT NOT NULL, body_sha256 TEXT NOT NULL
);
CREATE TRIGGER WatchRecipeEvents_immutable_update BEFORE UPDATE ON WatchRecipeEvents
BEGIN SELECT RAISE(ABORT,'Recipe events are immutable.'); END;
CREATE TRIGGER WatchRecipeEvents_immutable_delete BEFORE DELETE ON WatchRecipeEvents
BEGIN SELECT RAISE(ABORT,'Recipe events are immutable.'); END;
CREATE TRIGGER WatchRecipeApprovals_immutable_update BEFORE UPDATE ON WatchRecipeApprovals
BEGIN SELECT RAISE(ABORT,'Recipe approvals are immutable.'); END;
CREATE TRIGGER WatchRecipeApprovals_immutable_delete BEFORE DELETE ON WatchRecipeApprovals
BEGIN SELECT RAISE(ABORT,'Recipe approvals are immutable.'); END;
