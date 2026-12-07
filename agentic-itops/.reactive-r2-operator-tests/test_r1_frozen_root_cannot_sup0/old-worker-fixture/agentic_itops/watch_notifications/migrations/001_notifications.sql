SET XACT_ABORT ON;
IF OBJECT_ID(N'dbo.WatchNotificationPolicies', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchNotificationEnrollment', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchNotificationDecisions', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchNotificationOutbox', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchNotificationAttempts', N'U') IS NOT NULL
 OR OBJECT_ID(N'dbo.WatchNotificationReceipts', N'U') IS NOT NULL
    THROW 51000, 'Untracked watch notification schema exists; reconcile migrations.', 1;

CREATE TABLE dbo.WatchNotificationPolicies (
    watch_id varchar(96) NOT NULL PRIMARY KEY,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    body_sha256 char(64) NOT NULL
);
CREATE TABLE dbo.WatchNotificationEnrollment (
    watch_id varchar(96) NOT NULL,
    authority_id char(64) NOT NULL,
    case_id char(64) NOT NULL,
    sequence bigint NOT NULL CHECK(sequence>0),
    PRIMARY KEY(watch_id,authority_id,case_id),
    FOREIGN KEY(watch_id) REFERENCES dbo.WatchNotificationPolicies(watch_id)
);
CREATE TABLE dbo.WatchNotificationDecisions (
    watch_id varchar(96) NOT NULL,
    delivery_id char(64) NOT NULL,
    case_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,delivery_id),
    FOREIGN KEY(watch_id) REFERENCES dbo.WatchNotificationPolicies(watch_id)
);
CREATE INDEX IX_WatchNotificationDecisions_Case ON dbo.WatchNotificationDecisions(watch_id,case_id);
CREATE TABLE dbo.WatchNotificationOutbox (
    watch_id varchar(96) NOT NULL,
    delivery_id char(64) NOT NULL,
    case_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    state nvarchar(max) NOT NULL CHECK(ISJSON(state)=1),
    state_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,delivery_id),
    FOREIGN KEY(watch_id,delivery_id) REFERENCES dbo.WatchNotificationDecisions(watch_id,delivery_id)
);
CREATE INDEX IX_WatchNotificationOutbox_Case ON dbo.WatchNotificationOutbox(watch_id,case_id,delivery_id);
CREATE TABLE dbo.WatchNotificationAttempts (
    watch_id varchar(96) NOT NULL,
    delivery_id char(64) NOT NULL,
    attempt_id char(64) NOT NULL,
    ordinal int NOT NULL CHECK(ordinal>0 AND ordinal<=5),
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,delivery_id,attempt_id),
    UNIQUE(watch_id,delivery_id,ordinal),
    FOREIGN KEY(watch_id,delivery_id) REFERENCES dbo.WatchNotificationOutbox(watch_id,delivery_id)
);
CREATE TABLE dbo.WatchNotificationReceipts (
    watch_id varchar(96) NOT NULL,
    delivery_id char(64) NOT NULL,
    receipt_id char(64) NOT NULL,
    attempt_id char(64) NOT NULL,
    body nvarchar(max) NOT NULL CHECK(ISJSON(body)=1),
    body_sha256 char(64) NOT NULL,
    PRIMARY KEY(watch_id,delivery_id,receipt_id),
    FOREIGN KEY(watch_id,delivery_id,attempt_id) REFERENCES dbo.WatchNotificationAttempts(watch_id,delivery_id,attempt_id)
);
