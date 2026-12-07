SET XACT_ABORT ON;

IF OBJECT_ID(N'dbo.WatchOutputPolicies', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchOutputRuns', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchOutputCases', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchOutputRevisions', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchOutputPreviews', N'U') IS NOT NULL
    THROW 51000, 'Untracked watch output schema exists; reconcile migrations.', 1;

CREATE TABLE dbo.WatchOutputPolicies (
    watch_id varchar(96) NOT NULL PRIMARY KEY,
    identity_hash char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1)
);
CREATE TABLE dbo.WatchOutputRuns (
    watch_id varchar(96) NOT NULL,
    run_key char(64) NOT NULL,
    run_id varchar(256) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    PRIMARY KEY(watch_id,run_key),
    FOREIGN KEY(watch_id) REFERENCES dbo.WatchOutputPolicies(watch_id)
);
CREATE TABLE dbo.WatchOutputCases (
    watch_id varchar(96) NOT NULL,
    case_id char(64) NOT NULL,
    run_key char(64) NOT NULL,
    run_id varchar(256) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,case_id),
    FOREIGN KEY(watch_id,run_key) REFERENCES dbo.WatchOutputRuns(watch_id,run_key)
);
CREATE INDEX IX_WatchOutputCases_Run ON dbo.WatchOutputCases(watch_id,run_id,case_id);
CREATE TABLE dbo.WatchOutputRevisions (
    watch_id varchar(96) NOT NULL,
    case_id char(64) NOT NULL,
    revision_id char(64) NOT NULL,
    sequence bigint NOT NULL CHECK(sequence>0),
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,case_id,revision_id),
    UNIQUE(watch_id,case_id,sequence),
    FOREIGN KEY(watch_id,case_id) REFERENCES dbo.WatchOutputCases(watch_id,case_id)
);
CREATE TABLE dbo.WatchOutputPreviews (
    watch_id varchar(96) NOT NULL,
    preview_id char(64) NOT NULL,
    case_id char(64) NOT NULL,
    revision_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK (ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,preview_id),
    UNIQUE(watch_id,case_id,revision_id),
    FOREIGN KEY(watch_id,case_id,revision_id)
        REFERENCES dbo.WatchOutputRevisions(watch_id,case_id,revision_id)
);
CREATE INDEX IX_WatchOutputPreviews_Case ON dbo.WatchOutputPreviews(watch_id,case_id,preview_id);
