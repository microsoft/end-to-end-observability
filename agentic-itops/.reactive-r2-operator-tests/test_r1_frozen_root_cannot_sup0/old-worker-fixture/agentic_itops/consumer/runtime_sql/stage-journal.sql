IF OBJECT_ID('dbo.consumer_stage_events', 'U') IS NULL
CREATE TABLE dbo.consumer_stage_events (
    workflow_id char(64) COLLATE Latin1_General_100_BIN2 NOT NULL,
    sequence int NOT NULL CHECK (sequence BETWEEN 1 AND 512),
    stage_attempt_id char(32) COLLATE Latin1_General_100_BIN2 NOT NULL,
    event_kind varchar(32) COLLATE Latin1_General_100_BIN2 NOT NULL
        CHECK (event_kind IN ('stage_started','invocation_intent','provider_returned',
                             'stage_validated','stage_failed','workflow_failed')),
    invocation_id char(32) COLLATE Latin1_General_100_BIN2 NULL,
    fencing_token bigint NOT NULL CHECK (fencing_token > 0),
    metadata_json nvarchar(max) NOT NULL
        CHECK (ISJSON(metadata_json)=1 AND DATALENGTH(metadata_json)<=16000),
    created_at datetime2(7) NOT NULL,
    CONSTRAINT PK_consumer_stage_events PRIMARY KEY (workflow_id,sequence),
    CONSTRAINT FK_consumer_stage_events_application FOREIGN KEY (workflow_id)
        REFERENCES dbo.consumer_application_runs(workflow_id)
);
-- batch
CREATE OR ALTER TRIGGER dbo.consumer_stage_events_immutable
ON dbo.consumer_stage_events AFTER UPDATE, DELETE AS
BEGIN
    SET NOCOUNT ON;
    IF EXISTS (SELECT 1 FROM deleted)
        THROW 51003, 'Stage journal is append-only', 1;
END;
