-- Additive watch-recipes/001. Never adopt an untracked complete or partial schema.
IF OBJECT_ID(N'dbo.WatchRecipePlans', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchRecipeJobs', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchRecipeEvents', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchRecipeApprovals', N'U') IS NOT NULL
 THROW 51000, 'Untracked watch-recipes schema exists; explicit reconciliation required.', 1;

CREATE TABLE dbo.WatchRecipePlans (
    plan_id char(64) NOT NULL PRIMARY KEY, scope_sha256 char(64) NOT NULL,
    created_at varchar(32) NOT NULL, body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1)
);
CREATE INDEX IX_WatchRecipePlans_scope ON dbo.WatchRecipePlans(scope_sha256,created_at,plan_id);
CREATE TABLE dbo.WatchRecipeJobs (
    job_id char(64) NOT NULL PRIMARY KEY,
    plan_id char(64) NOT NULL REFERENCES dbo.WatchRecipePlans(plan_id),
    ordinal int NOT NULL, state varchar(16) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    CONSTRAINT UQ_WatchRecipeJobs_order UNIQUE(plan_id,ordinal)
);
CREATE INDEX IX_WatchRecipeJobs_claim ON dbo.WatchRecipeJobs(plan_id,state,ordinal);
CREATE TABLE dbo.WatchRecipeEvents (
    job_id char(64) NOT NULL REFERENCES dbo.WatchRecipeJobs(job_id),
    sequence int NOT NULL, event_id char(64) NOT NULL, kind varchar(32) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1), body_sha256 char(64) NOT NULL,
    CONSTRAINT PK_WatchRecipeEvents PRIMARY KEY(job_id,sequence),
    CONSTRAINT UQ_WatchRecipeEvents_id UNIQUE(job_id,event_id)
);
CREATE TABLE dbo.WatchRecipeApprovals (
    approval_id char(64) NOT NULL PRIMARY KEY,
    plan_id char(64) NOT NULL UNIQUE REFERENCES dbo.WatchRecipePlans(plan_id),
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1), body_sha256 char(64) NOT NULL
);
EXEC(N'CREATE TRIGGER dbo.WatchRecipeEvents_immutable ON dbo.WatchRecipeEvents AFTER UPDATE, DELETE AS BEGIN SET NOCOUNT ON; THROW 51000, ''Recipe events are immutable.'', 1; END');
EXEC(N'CREATE TRIGGER dbo.WatchRecipeApprovals_immutable ON dbo.WatchRecipeApprovals AFTER UPDATE, DELETE AS BEGIN SET NOCOUNT ON; THROW 51000, ''Recipe approvals are immutable.'', 1; END');
