-- Manual only. Run with psql -X -v ON_ERROR_STOP=1 after the verified release.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
LOCK TABLE email_config IN SHARE MODE;
LOCK TABLE email_app_senders IN SHARE ROW EXCLUSIVE MODE;
DO $copy$
DECLARE
    total integer;
    added integer;
    missing integer;
BEGIN
    IF NOT EXISTS (SELECT FROM email_config) OR
       EXISTS (SELECT FROM email_config WHERE is_active IS NOT FALSE) OR
       EXISTS (SELECT FROM email_records WHERE status='pending') THEN
        RAISE EXCEPTION 'Mail must be paused with no pending messages';
    END IF;
    PERFORM id FROM users WHERE role='team_admin' AND is_active AND deleted_at IS NULL
        AND ((id=121 AND username='AK-AGR') OR (id=17 AND username='AK-MX'))
        ORDER BY id FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Missing teams'; END IF;
    GET DIAGNOSTICS total = ROW_COUNT;
    IF total <> 2 THEN RAISE EXCEPTION 'Team ID/name or status mismatch'; END IF;
    SELECT count(*) INTO total FROM email_app_senders WHERE team_creator_id=121;
    IF total=0 THEN RAISE EXCEPTION 'AK-AGR has no team-owned senders'; END IF;
    INSERT INTO email_app_senders(app_name,from_email,from_name,is_active,team_creator_id,created_at,updated_at)
    SELECT s.app_name,s.from_email,s.from_name,s.is_active,17,
           now() AT TIME ZONE 'UTC',now() AT TIME ZONE 'UTC'
    FROM email_app_senders s WHERE s.team_creator_id=121 AND NOT EXISTS (
        SELECT FROM email_app_senders t WHERE t.team_creator_id=17
        AND lower(trim(t.app_name))=lower(trim(s.app_name)));
    GET DIAGNOSTICS added = ROW_COUNT;
    SELECT count(*) INTO missing FROM email_app_senders s
    WHERE s.team_creator_id=121 AND NOT EXISTS (
        SELECT FROM email_app_senders t WHERE t.team_creator_id=17
        AND lower(trim(t.app_name))=lower(trim(s.app_name)));
    IF missing<>0 THEN RAISE EXCEPTION 'Incomplete copy'; END IF;
    RAISE NOTICE 'AK-AGR % / AK-MX added % / already present % / missing %',total,added,total-added,missing;
END $copy$;
SELECT count(*) AS matched_apps, count(*) FILTER (WHERE
    (s.from_email,s.from_name,s.is_active) IS DISTINCT FROM
    (t.from_email,t.from_name,t.is_active)) AS preserved_differences
FROM email_app_senders s JOIN email_app_senders t
 ON lower(trim(t.app_name))=lower(trim(s.app_name))
WHERE s.team_creator_id=121 AND t.team_creator_id=17;
COMMIT;
