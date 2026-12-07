CREATE TABLE WatchNotificationPolicies (
    watch_id TEXT NOT NULL PRIMARY KEY,
    body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL
);
CREATE TABLE WatchNotificationEnrollment (
    watch_id TEXT NOT NULL,
    authority_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK(sequence>0),
    PRIMARY KEY(watch_id,authority_id,case_id),
    FOREIGN KEY(watch_id) REFERENCES WatchNotificationPolicies(watch_id)
);
CREATE TABLE WatchNotificationDecisions (
    watch_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,delivery_id),
    FOREIGN KEY(watch_id) REFERENCES WatchNotificationPolicies(watch_id)
);
CREATE INDEX IX_WatchNotificationDecisions_Case ON WatchNotificationDecisions(watch_id,case_id);
CREATE TABLE WatchNotificationOutbox (
    watch_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    case_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK(json_valid(state)),
    state_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,delivery_id),
    FOREIGN KEY(watch_id,delivery_id) REFERENCES WatchNotificationDecisions(watch_id,delivery_id)
);
CREATE INDEX IX_WatchNotificationOutbox_Case ON WatchNotificationOutbox(watch_id,case_id,delivery_id);
CREATE TABLE WatchNotificationAttempts (
    watch_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal>0 AND ordinal<=5),
    body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,delivery_id,attempt_id),
    UNIQUE(watch_id,delivery_id,ordinal),
    FOREIGN KEY(watch_id,delivery_id) REFERENCES WatchNotificationOutbox(watch_id,delivery_id)
);
CREATE TABLE WatchNotificationReceipts (
    watch_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    body TEXT NOT NULL CHECK(json_valid(body)),
    body_sha256 TEXT NOT NULL,
    PRIMARY KEY(watch_id,delivery_id,receipt_id),
    FOREIGN KEY(watch_id,delivery_id,attempt_id) REFERENCES WatchNotificationAttempts(watch_id,delivery_id,attempt_id)
);
