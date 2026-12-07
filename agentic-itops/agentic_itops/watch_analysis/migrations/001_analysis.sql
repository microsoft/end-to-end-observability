-- Namespace watch-analysis/001. Additive; no M1 schema or collection changes.
-- Ledger supplies replay idempotence. Refuse complete AND partial untracked schemas.
IF OBJECT_ID(N'dbo.WatchAnalysisPolicies', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAnalysisEvidence', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAnalysisRuns', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAnalysisSnapshots', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAnalysisRevisions', N'U') IS NOT NULL
 THROW 51000, 'Untracked watch-analysis schema exists; explicit reconciliation required.', 1;

CREATE TABLE dbo.WatchAnalysisPolicies (
    watch_id nvarchar(96) NOT NULL PRIMARY KEY, identity_hash char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1)
);
CREATE TABLE dbo.WatchAnalysisEvidence (
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAnalysisPolicies(watch_id),
    event_key char(64) NOT NULL, source_hash char(64) NOT NULL, run_key char(64) NOT NULL,
    receipt_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT PK_WatchAnalysisEvidence PRIMARY KEY(watch_id,event_key,source_hash)
);
CREATE INDEX IX_WatchAnalysisEvidence_run
 ON dbo.WatchAnalysisEvidence(watch_id,run_key,event_key,source_hash);
CREATE TABLE dbo.WatchAnalysisRuns (
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAnalysisPolicies(watch_id),
    run_key char(64) NOT NULL, run_id nvarchar(256) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT PK_WatchAnalysisRuns PRIMARY KEY(watch_id,run_key)
);
CREATE UNIQUE INDEX IX_WatchAnalysisRuns_id ON dbo.WatchAnalysisRuns(watch_id,run_id);
CREATE TABLE dbo.WatchAnalysisSnapshots (
    snapshot_id char(64) NOT NULL PRIMARY KEY,
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAnalysisPolicies(watch_id),
    run_key char(64) NOT NULL, body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1)
);
CREATE TABLE dbo.WatchAnalysisRevisions (
    revision_id char(64) NOT NULL PRIMARY KEY,
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAnalysisPolicies(watch_id),
    run_key char(64) NOT NULL, sequence int NOT NULL,
    snapshot_id char(64) NOT NULL REFERENCES dbo.WatchAnalysisSnapshots(snapshot_id),
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT UQ_WatchAnalysisRevisions_sequence UNIQUE(watch_id,run_key,sequence)
);
CREATE INDEX IX_WatchAnalysisRevisions_history
 ON dbo.WatchAnalysisRevisions(watch_id,run_key,sequence DESC);
