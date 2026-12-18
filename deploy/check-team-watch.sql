BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='15s';
SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS now_ve,
       current_setting('transaction_read_only') AS read_only;
SELECT u.id,u.username,coalesce(b.settings::jsonb->>'work_watch','false') AS watch_enabled,
       (SELECT count(*) FROM users m WHERE m.team_creator_id=u.id AND m.role='team_member'
           AND m.is_active AND m.deleted_at IS NULL) AS members
FROM users u LEFT JOIN business_access b ON b.uid=u.id AND b.team_id=u.id
WHERE u.role='team_admin' AND u.deleted_at IS NULL ORDER BY u.id;
SELECT count(*)>0 AND bool_and(is_active IS FALSE) AS paused FROM email_config \gset
\if :paused
\echo '邮箱暂停'
\else
DO $$ BEGIN RAISE EXCEPTION 'Mail pause not confirmed'; END $$;
\endif
SELECT EXISTS(SELECT 1 FROM users u JOIN business_access b ON b.uid=u.id AND b.team_id=u.id
    WHERE u.id=17 AND u.username='AK-MX' AND u.role='team_admin' AND u.is_active AND u.deleted_at IS NULL
    AND jsonb_typeof(b.settings::jsonb)='object'
    AND ((:preflight AND NOT (b.settings::jsonb ? 'work_watch')) OR b.settings::jsonb @> '{"work_watch":true}'))
    AND NOT EXISTS(SELECT 1 FROM business_access WHERE uid=team_id AND uid<>17
        AND settings::jsonb @> '{"work_watch":true}') AS valid \gset
\if :valid
\echo 'AK-MX 身份及首次启用范围检查通过'
\else
DO $$ BEGIN RAISE EXCEPTION 'Check AK-MX and existing team watch preferences'; END $$;
\endif
ROLLBACK;
