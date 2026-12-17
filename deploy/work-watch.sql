BEGIN;
SET LOCAL lock_timeout='5s';
CREATE TABLE IF NOT EXISTS work_watch (
    uid INTEGER PRIMARY KEY REFERENCES users(id),
    team INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('working','break','off')),
    since_ms BIGINT NOT NULL,
    last_ms BIGINT NOT NULL,
    kind TEXT NOT NULL
);
GRANT SELECT, INSERT, UPDATE ON work_watch TO sms_runtime;
COMMIT;
