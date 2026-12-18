-- One-time opt-in for the confirmed production team. Never reset an explicit choice.
BEGIN;
SET LOCAL lock_timeout='3s';
SET LOCAL statement_timeout='15s';
DO $watch$
DECLARE
    prior text;
    updated text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM email_config)
       OR EXISTS (SELECT 1 FROM email_config WHERE is_active IS DISTINCT FROM false) THEN
        RAISE EXCEPTION 'Mail pause not confirmed';
    END IF;
    PERFORM id FROM users WHERE id=17 AND username='AK-MX' AND role='team_admin'
        AND is_active AND deleted_at IS NULL FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Check AK-MX identity'; END IF;
    SELECT settings INTO STRICT prior FROM business_access WHERE uid=17 AND team_id=17 FOR UPDATE;
    IF prior::jsonb ? 'work_watch' THEN
        RAISE NOTICE 'Existing watch preference preserved';
        RETURN;
    END IF;
    IF jsonb_typeof(prior::jsonb) <> 'object' OR EXISTS (
        SELECT 1 FROM business_access WHERE uid=team_id AND settings::jsonb @> '{"work_watch":true}'
    ) THEN RAISE EXCEPTION 'Review existing team policies'; END IF;
    updated := (prior::jsonb || '{"work_watch":true}'::jsonb)::text;
    UPDATE business_access SET settings=updated WHERE uid=17 AND team_id=17;
    UPDATE work_watch SET phase='off' WHERE team=17 AND phase<>'off';
    INSERT INTO access_history(actor_id,subject_id,team_id,previous,current_grants)
        VALUES (0,17,17,prior,updated);
END
$watch$;
SELECT u.id,u.username,coalesce(b.settings::jsonb->>'work_watch','false') AS watch_enabled
FROM users u LEFT JOIN business_access b ON b.uid=u.id AND b.team_id=u.id
WHERE u.role='team_admin' AND u.deleted_at IS NULL ORDER BY u.id;
COMMIT;
