-- Explicit deployment migration, never executed by runtime construction.
-- All timestamps in JSON are timezone-explicit UTC. Policy-row locks fence every write.
-- The migration ledger supplies replay idempotence; never adopt an untracked
-- complete or partial watch schema merely because one sentinel table is absent.
IF OBJECT_ID(N'dbo.WatchPolicies', N'U') IS NOT NULL
   OR OBJECT_ID(N'dbo.WatchIntervals', N'U') IS NOT NULL
   OR OBJECT_ID(N'dbo.WatchReceipts', N'U') IS NOT NULL
   OR OBJECT_ID(N'dbo.WatchEvents', N'U') IS NOT NULL
   OR OBJECT_ID(N'dbo.WatchRuns', N'U') IS NOT NULL
    THROW 51000, 'Untracked watch schema exists; explicit migration reconciliation required.', 1;

IF OBJECT_ID(N'dbo.WatchPolicies', N'U') IS NULL
CREATE TABLE dbo.WatchPolicies (
    watch_id nvarchar(96) NOT NULL PRIMARY KEY,
    identity_hash char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1)
);
IF OBJECT_ID(N'dbo.WatchIntervals', N'U') IS NULL
CREATE TABLE dbo.WatchIntervals (
    interval_id char(64) NOT NULL PRIMARY KEY,
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchPolicies(watch_id),
    lane varchar(16) NOT NULL,
    start_at varchar(32) NOT NULL,
    end_at varchar(32) NOT NULL,
    state varchar(16) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1)
);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name=N'IX_WatchIntervals_pending'
               AND object_id=OBJECT_ID(N'dbo.WatchIntervals'))
CREATE INDEX IX_WatchIntervals_pending ON dbo.WatchIntervals(watch_id,state,lane,start_at);
IF OBJECT_ID(N'dbo.WatchReceipts', N'U') IS NULL
CREATE TABLE dbo.WatchReceipts (
    receipt_id char(64) NOT NULL PRIMARY KEY,
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchPolicies(watch_id),
    interval_id char(64) NOT NULL REFERENCES dbo.WatchIntervals(interval_id),
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1)
);
IF OBJECT_ID(N'dbo.WatchEvents', N'U') IS NULL
CREATE TABLE dbo.WatchEvents (
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchPolicies(watch_id),
    event_key char(64) NOT NULL,
    source_hash char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    CONSTRAINT PK_WatchEvents PRIMARY KEY(watch_id,event_key,source_hash)
);
IF OBJECT_ID(N'dbo.WatchRuns', N'U') IS NULL
CREATE TABLE dbo.WatchRuns (
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchPolicies(watch_id),
    run_key char(64) NOT NULL,
    last_capture varchar(32) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    CONSTRAINT PK_WatchRuns PRIMARY KEY(watch_id,run_key)
);
IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name=N'IX_WatchRuns_capture'
               AND object_id=OBJECT_ID(N'dbo.WatchRuns'))
CREATE INDEX IX_WatchRuns_capture ON dbo.WatchRuns(watch_id,last_capture);
