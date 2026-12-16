-- PostgreSQL. No names, numbers, secrets or message bodies in the output.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT current_setting('transaction_read_only') AS read_only,
       count(*)>0 AND bool_and(is_active IS FALSE) AS mail_paused FROM email_config;

WITH team AS (
 SELECT u.id, lower(trim(u.country)) AS home, u.is_active,
        coalesce(b.settings::jsonb,'{}') AS cfg
 FROM users u LEFT JOIN business_access b ON b.uid=u.id
 WHERE u.username='AK-MX' AND u.deleted_at IS NULL AND u.role='team_admin'
), flags AS (
 SELECT id, is_active, home,
        coalesce((cfg->>'create')::boolean,true) AS can_create,
        coalesce((cfg->>'manage')::boolean,true) AS manage,
        coalesce((cfg->>'voice')::boolean,true) AS voice,
        coalesce((cfg->>'cross')::boolean,true) AS cross_country,
        coalesce(cfg->'voice_countries',jsonb_build_array(home)) ? 'ar' AS ar
 FROM team
)
SELECT *, is_active AND can_create AND manage AND voice AND ar
          AND (cross_country OR home='ar') AS ar_on_create,
       (SELECT count(*) FROM extensions WHERE country='ar' AND assigned_to IS NULL)
          AS raw_unassigned_ar FROM flags;

-- Compare each account once even after multiple cycles of username reuse.
-- Counts are ownership checks, not charges or summed attempts.
WITH pairs AS (
 SELECT a.id AS old_id, n.id AS new_id FROM users a JOIN users n USING(username)
 WHERE a.deleted_at IS NOT NULL AND n.deleted_at IS NULL
), ids AS (
 SELECT old_id AS id,new_id FROM pairs UNION SELECT new_id,new_id FROM pairs
), owners AS (
 SELECT i.new_id,u.* FROM ids i JOIN users u USING(id)
), events AS (
 SELECT created_by AS id,'sms' AS kind,created_at AS at FROM sms_records
 UNION ALL SELECT created_by,'attempt',created_at FROM sms_attempts
 UNION ALL SELECT created_by,'mail',created_at FROM email_records
 UNION ALL SELECT created_by,'voice',created_at FROM voice_records
 UNION ALL SELECT account_id,'cdr',started_at FROM infinity_cdr
), counts AS (
 SELECT o.id, count(*) FILTER(WHERE kind='sms') AS sms,
        count(*) FILTER(WHERE kind='attempt') AS attempts,
        count(*) FILTER(WHERE kind='mail') AS mail,
        count(*) FILTER(WHERE kind='voice') AS local_calls,
        count(*) FILTER(WHERE kind='cdr') AS infinity_calls,
        count(*) FILTER(WHERE e.at<o.created_at) AS before_creation,
        count(*) FILTER(WHERE e.at IS NULL OR o.created_at IS NULL) AS unknown_time
 FROM owners o JOIN events e ON e.id=o.id GROUP BY o.id
)
SELECT o.new_id,o.id AS owner_id,o.team_creator_id AS team,
       o.deleted_at IS NOT NULL AS archived,
       (o.deleted_at IS NOT NULL AND (o.is_active OR coalesce(o.session_token,'')<>''
        OR coalesce(o.extnumber,'')<>'' OR EXISTS (SELECT 1 FROM extensions WHERE assigned_to=o.id)))
          AS archive_conflict,
       o.permissions IS NOT NULL AS personal_menu,
       EXISTS (SELECT 1 FROM business_access WHERE uid=o.id) AS service_config,
       (SELECT count(*) FROM access_grants WHERE subject_id=o.id) AS grants,
       coalesce(sms,0) AS sms,coalesce(attempts,0) AS attempts,coalesce(mail,0) AS mail,
       coalesce(local_calls,0) AS local_calls,coalesce(infinity_calls,0) AS infinity_calls,
       coalesce(before_creation,0) AS before_creation,coalesce(unknown_time,0) AS unknown_time
FROM owners o LEFT JOIN counts c ON c.id=o.id ORDER BY o.new_id,o.id;
ROLLBACK;
