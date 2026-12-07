-- Additive watch-agent/001. Never adopt any untracked complete or partial schema.
IF OBJECT_ID(N'dbo.WatchAgentPolicies', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAgentRuns', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAgentReviews', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAgentContexts', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAgentEvents', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchAgentAssessments', N'U') IS NOT NULL
 THROW 51000, 'Untracked watch-agent schema exists; explicit reconciliation required.', 1;

CREATE TABLE dbo.WatchAgentPolicies (
    watch_id nvarchar(96) NOT NULL PRIMARY KEY, identity_hash char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1)
);
CREATE TABLE dbo.WatchAgentRuns (
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAgentPolicies(watch_id),
    run_key char(64) NOT NULL, run_id nvarchar(256) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT PK_WatchAgentRuns PRIMARY KEY(watch_id,run_key),
    CONSTRAINT UQ_WatchAgentRuns_id UNIQUE(watch_id,run_id)
);
CREATE TABLE dbo.WatchAgentReviews (
    review_id char(64) NOT NULL PRIMARY KEY,
    watch_id nvarchar(96) NOT NULL REFERENCES dbo.WatchAgentPolicies(watch_id),
    run_key char(64) NOT NULL, revision_id char(64) NOT NULL, profile_identity char(64) NOT NULL,
    admitted_at varchar(32) NOT NULL, state varchar(16) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT UQ_WatchAgentReviews_identity UNIQUE(watch_id,run_key,revision_id,profile_identity)
);
CREATE INDEX IX_WatchAgentReviews_rate ON dbo.WatchAgentReviews(watch_id,admitted_at);
CREATE INDEX IX_WatchAgentReviews_recovery ON dbo.WatchAgentReviews(watch_id,state,admitted_at,review_id);
CREATE INDEX IX_WatchAgentReviews_history ON dbo.WatchAgentReviews(watch_id,run_key,admitted_at DESC,review_id);
CREATE TABLE dbo.WatchAgentContexts (
    review_id char(64) NOT NULL PRIMARY KEY REFERENCES dbo.WatchAgentReviews(review_id),
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1), body_sha256 char(64) NOT NULL
);
CREATE TABLE dbo.WatchAgentEvents (
    review_id char(64) NOT NULL REFERENCES dbo.WatchAgentReviews(review_id),
    sequence int NOT NULL, event_id char(64) NOT NULL, kind varchar(32) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1), body_sha256 char(64) NOT NULL,
    CONSTRAINT PK_WatchAgentEvents PRIMARY KEY(review_id,sequence),
    CONSTRAINT UQ_WatchAgentEvents_identity UNIQUE(review_id,event_id)
);
CREATE TABLE dbo.WatchAgentAssessments (
    review_id char(64) NOT NULL PRIMARY KEY REFERENCES dbo.WatchAgentReviews(review_id),
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1), body_sha256 char(64) NOT NULL
);
EXEC(N'CREATE TRIGGER dbo.WatchAgentContexts_immutable ON dbo.WatchAgentContexts AFTER UPDATE, DELETE AS BEGIN SET NOCOUNT ON; THROW 51000, ''Agent contexts are immutable.'', 1; END');
EXEC(N'CREATE TRIGGER dbo.WatchAgentEvents_immutable ON dbo.WatchAgentEvents AFTER UPDATE, DELETE AS BEGIN SET NOCOUNT ON; THROW 51000, ''Agent events are immutable.'', 1; END');
EXEC(N'CREATE TRIGGER dbo.WatchAgentAssessments_immutable ON dbo.WatchAgentAssessments AFTER UPDATE, DELETE AS BEGIN SET NOCOUNT ON; THROW 51000, ''Agent assessments are immutable.'', 1; END');
