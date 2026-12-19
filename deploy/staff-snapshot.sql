\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='45s';
SET LOCAL lock_timeout='2s';
SET LOCAL TIME ZONE 'UTC';
DO $guard$
BEGIN
 IF current_database()<>'sms_platform' OR NOT EXISTS (SELECT FROM email_config WHERE provider='ses')
   OR EXISTS (SELECT FROM email_config WHERE is_active IS NOT FALSE)
   OR EXISTS (SELECT FROM email_records WHERE status='pending') THEN
   RAISE EXCEPTION 'Mail must remain paused with no pending mail';
 END IF;
 IF NOT EXISTS (SELECT FROM system_settings WHERE key='sms_billing_rule_version'
                AND value='v6-approved-latin-160-spanish-cjk-70') THEN
    RAISE EXCEPTION 'Unexpected billing fence';
 END IF;
END $guard$;
\if :quiet
DO $quiet$
BEGIN
 IF EXISTS (SELECT FROM users WHERE role='team_member' AND is_active AND deleted_at IS NULL
   AND coalesce(session_token,'')<>'' AND (nullif(last_login_at,'') IS NULL OR last_login_at::timestamp >=
    date_trunc('day',now() AT TIME ZONE 'America/Caracas')+interval '6 hours'))
   OR EXISTS (SELECT FROM work_presence WHERE exit_ms IS NULL AND beat>=extract(epoch from now()-interval '5 minutes')*1000)
 THEN RAISE EXCEPTION 'Staff session or heartbeat active'; END IF;
 IF EXISTS (SELECT FROM sms_records WHERE status='pending' OR
            (status='scheduled' AND (scheduled_at IS NULL OR scheduled_at<=now()+interval '15 minutes')))
 THEN RAISE EXCEPTION 'SMS pending or scheduled soon'; END IF;
END $quiet$;
\endif
SELECT count(*),count(*) FILTER(WHERE status='sent'),count(*) FILTER(WHERE status='pending'),
       count(*) FILTER(WHERE status='failed'),count(*) FILTER(WHERE status='suppressed'),
       count(billed_micros),coalesce(sum(billed_micros),0) FROM email_records;
SELECT md5(coalesce(string_agg(rowdata,',' ORDER BY rowdata),'')) FROM (
 SELECT 'grant'||to_jsonb(a)::text rowdata FROM access_grants a UNION ALL
 SELECT 'business'||to_jsonb(b)::text FROM business_access b UNION ALL
 SELECT 'menu'||to_jsonb(r)::text FROM role_permissions r UNION ALL
 SELECT 'price'||to_jsonb(p)::text FROM sms_billing_prices p UNION ALL
 SELECT 'legacy'||to_jsonb(m)::text FROM mail_billing_baseline m UNION ALL
 SELECT 'team'||to_jsonb(t)::text FROM team_config t UNION ALL
 SELECT 'account'||jsonb_build_array(id,role,team_creator_id,is_active,deleted_at,permissions,daily_limit)::text FROM users
) rows;
ROLLBACK;
