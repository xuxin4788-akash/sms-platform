\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path=public;
SET LOCAL lock_timeout='3s';
DO $$
BEGIN
    IF current_database() <> 'sms_platform' OR current_user <> 'sms_user' THEN
        RAISE EXCEPTION 'Unexpected database or operator';
    END IF;
END $$;
-- BEGIN SHARED SCHEMA
CREATE TABLE IF NOT EXISTS staff_profiles (
    id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE, full_name TEXT NOT NULL,
    team_id INTEGER NOT NULL REFERENCES users(id), lead_id INTEGER REFERENCES users(id),
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL REFERENCES users(id), created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS staff_roster ON staff_profiles(team_id,lead_id);
CREATE TABLE IF NOT EXISTS staff_bindings (
    id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    account_id INTEGER NOT NULL REFERENCES users(id), slot INTEGER NOT NULL CHECK(slot IN (1,2)),
    bound_by INTEGER NOT NULL REFERENCES users(id), started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP, ended_by INTEGER REFERENCES users(id), end_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_account ON staff_bindings(account_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS staff_slot ON staff_bindings(profile_id,slot) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS staff_requests (
    id TEXT PRIMARY KEY, binding_id TEXT NOT NULL REFERENCES staff_bindings(id),
    requested_by INTEGER NOT NULL REFERENCES users(id), requested_at TIMESTAMP NOT NULL,
    decision TEXT CHECK(decision IN ('approve','reject','closed')),
    decided_by INTEGER REFERENCES users(id), decided_at TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS staff_pending ON staff_requests(binding_id) WHERE decision IS NULL;
CREATE TABLE IF NOT EXISTS staff_documents (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id),
    field TEXT NOT NULL CHECK(field IN ('identity','portrait','front','back')),
    ciphertext TEXT NOT NULL, version TEXT NOT NULL,
    PRIMARY KEY(profile_id,field)
);
CREATE TABLE IF NOT EXISTS staff_document_log (
    profile_id TEXT NOT NULL REFERENCES staff_profiles(id), actor INTEGER NOT NULL REFERENCES users(id),
    operation TEXT NOT NULL, field TEXT NOT NULL, occurred_at TIMESTAMP NOT NULL
);
-- END SHARED SCHEMA
GRANT SELECT, INSERT, UPDATE ON staff_documents TO sms_runtime;
GRANT INSERT ON staff_document_log TO sms_runtime;
GRANT SELECT, INSERT, UPDATE ON staff_profiles,staff_bindings,staff_requests TO sms_runtime;
COMMIT;
