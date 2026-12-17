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
CREATE TABLE IF NOT EXISTS work_presence (
    uid INTEGER PRIMARY KEY REFERENCES users(id),
    team INTEGER NOT NULL, beat BIGINT NOT NULL, exit_ms BIGINT
);
CREATE TABLE IF NOT EXISTS work_event (
    eid TEXT PRIMARY KEY, uid INTEGER NOT NULL REFERENCES users(id), team INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('idle','logout','lost','replace')),
    anchor BIGINT NOT NULL, issued BIGINT NOT NULL, recovered BIGINT,
    UNIQUE(uid,team,kind,anchor)
);
CREATE INDEX IF NOT EXISTS work_event_range ON work_event(team,uid,issued);
CREATE TABLE IF NOT EXISTS work_inbox (
    agent INTEGER NOT NULL REFERENCES users(id), eid TEXT NOT NULL REFERENCES work_event(eid),
    seen BIGINT, PRIMARY KEY(agent,eid)
);
CREATE INDEX IF NOT EXISTS work_inbox_unread ON work_inbox(agent,eid) WHERE seen IS NULL;
CREATE INDEX IF NOT EXISTS work_event_open ON work_event(uid,team) WHERE recovered IS NULL AND kind IN ('lost','logout');
GRANT SELECT, INSERT, UPDATE ON work_presence,work_event,work_inbox TO sms_runtime;

COMMIT;
