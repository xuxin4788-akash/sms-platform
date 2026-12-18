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
CREATE TABLE IF NOT EXISTS work_activity_mark (
    uid INTEGER NOT NULL, team INTEGER NOT NULL, shift_ms BIGINT NOT NULL,
    at_ms BIGINT NOT NULL, kind TEXT NOT NULL, phone_country TEXT NOT NULL,
    PRIMARY KEY(uid,team,shift_ms,at_ms,kind)
);
CREATE INDEX IF NOT EXISTS activity_mark_day ON work_activity_mark(at_ms,team,uid);
GRANT SELECT, INSERT ON work_activity_mark TO sms_runtime;
CREATE TABLE IF NOT EXISTS work_presence (
    uid INTEGER PRIMARY KEY REFERENCES users(id),
    team INTEGER NOT NULL, beat BIGINT NOT NULL, exit_ms BIGINT
);
CREATE TABLE IF NOT EXISTS work_event (
    eid TEXT PRIMARY KEY, uid INTEGER NOT NULL REFERENCES users(id), team INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('idle','idle_notice','idle_warning','logout','lost','replace','lunch','lunch_late')),
    anchor BIGINT NOT NULL, issued BIGINT NOT NULL, recovered BIGINT,
    UNIQUE(uid,team,kind,anchor)
);
DO $migration$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='work_event'::regclass
        AND conname='work_event_kind_check' AND pg_get_constraintdef(oid) NOT LIKE '%idle_warning%') THEN
        ALTER TABLE work_event DROP CONSTRAINT work_event_kind_check;
        ALTER TABLE work_event ADD CONSTRAINT work_event_kind_check
            CHECK (kind IN ('idle','idle_notice','idle_warning','logout','lost','replace','lunch','lunch_late'));
    END IF;
END
$migration$;
CREATE INDEX IF NOT EXISTS work_event_range ON work_event(team,uid,issued);
CREATE TABLE IF NOT EXISTS work_inbox (
    agent INTEGER NOT NULL REFERENCES users(id), eid TEXT NOT NULL REFERENCES work_event(eid),
    seen BIGINT, PRIMARY KEY(agent,eid)
);
CREATE INDEX IF NOT EXISTS work_inbox_unread ON work_inbox(agent,eid) WHERE seen IS NULL;
CREATE INDEX IF NOT EXISTS work_event_open ON work_event(uid,team) WHERE recovered IS NULL AND kind IN ('lost','logout');
GRANT SELECT, INSERT, UPDATE ON work_presence,work_event,work_inbox TO sms_runtime;

COMMIT;
