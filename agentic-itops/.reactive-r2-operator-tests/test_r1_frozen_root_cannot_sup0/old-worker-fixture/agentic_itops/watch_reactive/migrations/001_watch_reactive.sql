SET XACT_ABORT ON;
IF OBJECT_ID(N'dbo.WatchReactivePolicies', N'U') IS NULL
CREATE TABLE dbo.WatchReactivePolicies (
    watch_id varchar(96) NOT NULL PRIMARY KEY, body nvarchar(max) NOT NULL
);
-- batch
IF OBJECT_ID(N'dbo.WatchReactiveDecisions', N'U') IS NULL
CREATE TABLE dbo.WatchReactiveDecisions (
    decision_id char(64) NOT NULL PRIMARY KEY, watch_id varchar(96) NOT NULL,
    case_id char(64) NOT NULL, body nvarchar(max) NOT NULL, body_sha256 char(64) NOT NULL
);
-- batch
IF OBJECT_ID(N'dbo.WatchReactiveInvestigations', N'U') IS NULL
BEGIN
CREATE TABLE dbo.WatchReactiveInvestigations (
    investigation_id char(64) NOT NULL PRIMARY KEY, watch_id varchar(96) NOT NULL,
    case_id char(64) NOT NULL, activation_id char(64) NOT NULL, created_at varchar(32) NOT NULL,
    lease_until varchar(32) NOT NULL, state varchar(16) NOT NULL,
    body nvarchar(max) NOT NULL, body_sha256 char(64) NOT NULL, candidate_body nvarchar(max) NOT NULL
);
CREATE INDEX IX_WatchReactiveInvestigations_Watch
    ON dbo.WatchReactiveInvestigations(watch_id,investigation_id);
CREATE INDEX IX_WatchReactiveInvestigations_Activation
    ON dbo.WatchReactiveInvestigations(activation_id,created_at);
CREATE INDEX IX_WatchReactiveInvestigations_Time ON dbo.WatchReactiveInvestigations(created_at);
END;
-- batch
IF OBJECT_ID(N'dbo.WatchReactiveStages', N'U') IS NULL
CREATE TABLE dbo.WatchReactiveStages (
    stage_id char(64) NOT NULL PRIMARY KEY, investigation_id char(64) NOT NULL,
    sequence int NOT NULL, body nvarchar(max) NOT NULL, body_sha256 char(64) NOT NULL,
    CONSTRAINT UQ_WatchReactiveStages_Sequence UNIQUE(investigation_id,sequence),
    CONSTRAINT FK_WatchReactiveStages_Investigation FOREIGN KEY(investigation_id)
        REFERENCES dbo.WatchReactiveInvestigations(investigation_id)
);
-- batch
IF OBJECT_ID(N'dbo.WatchReactiveCalls', N'U') IS NULL
CREATE TABLE dbo.WatchReactiveCalls (
    call_id char(64) NOT NULL PRIMARY KEY, investigation_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL, body_sha256 char(64) NOT NULL,
    CONSTRAINT FK_WatchReactiveCalls_Investigation FOREIGN KEY(investigation_id)
        REFERENCES dbo.WatchReactiveInvestigations(investigation_id)
);
-- batch
EXEC(N'CREATE OR ALTER TRIGGER dbo.WatchReactiveDecisions_immutable
ON dbo.WatchReactiveDecisions AFTER UPDATE, DELETE AS
BEGIN SET NOCOUNT ON; THROW 51000, ''reactive decisions are immutable'', 1; END');
-- batch
EXEC(N'CREATE OR ALTER TRIGGER dbo.WatchReactiveStages_immutable
ON dbo.WatchReactiveStages AFTER UPDATE, DELETE AS
BEGIN SET NOCOUNT ON; THROW 51000, ''reactive stages are immutable'', 1; END');
-- batch
EXEC(N'CREATE OR ALTER TRIGGER dbo.WatchReactiveInvestigations_immutable
ON dbo.WatchReactiveInvestigations AFTER UPDATE, DELETE AS
BEGIN
    SET NOCOUNT ON;
    IF NOT EXISTS (SELECT 1 FROM inserted)
        THROW 51000, ''reactive investigations cannot be deleted'', 1;
    IF UPDATE(candidate_body) OR UPDATE(investigation_id) OR UPDATE(watch_id)
        OR UPDATE(case_id) OR UPDATE(activation_id) OR UPDATE(created_at) OR UPDATE(lease_until)
        THROW 51000, ''reactive candidate and claim identity are immutable'', 1;
END');
-- batch
EXEC(N'CREATE OR ALTER TRIGGER dbo.WatchReactiveCalls_no_delete
ON dbo.WatchReactiveCalls AFTER DELETE AS
BEGIN SET NOCOUNT ON; THROW 51000, ''reactive call intent cannot be deleted'', 1; END');
