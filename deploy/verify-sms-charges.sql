BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='3s';
DO $check$
BEGIN
    IF (SELECT count(*) FROM email_config)<>1 OR
       EXISTS(SELECT FROM email_config WHERE is_active IS DISTINCT FROM false)
    THEN RAISE EXCEPTION 'Mail is not paused'; END IF;
    IF NOT EXISTS(SELECT FROM system_settings WHERE key='sms_billing_rule_version'
                  AND value='v6-approved-latin-160-spanish-cjk-70')
    THEN RAISE EXCEPTION 'Historical segment recomputation fence missing'; END IF;
    IF NOT has_table_privilege('sms_runtime','sms_channel_guard','SELECT')
       OR NOT has_table_privilege('sms_runtime','sms_channel_guard','INSERT')
       OR NOT has_table_privilege('sms_runtime','sms_channel_guard','UPDATE')
    THEN RAISE EXCEPTION 'Missing channel guard grants'; END IF;
    IF EXISTS (
        -- Drive the check from marked records. Keep each UNION view lookup
        -- correlated by primary key even when PostgreSQL estimates no matches.
        SELECT FROM sms_records r
        LEFT JOIN LATERAL (
            SELECT billed_segments,quota_used FROM sms_attempts
            WHERE id=r.id AND retry_index=0 OFFSET 0
        ) a ON true
        LEFT JOIN LATERAL (
            SELECT billed_segments,quota_used FROM sms_billed_attempts
            WHERE id=r.id AND retry_index=0 OFFSET 0
        ) b ON true
        WHERE r.chargeable IS NOT NULL AND (
            a.quota_used IS NULL OR b.quota_used IS NULL
            OR a.billed_segments IS DISTINCT FROM b.billed_segments
            OR a.quota_used IS DISTINCT FROM b.quota_used
            OR a.quota_used IS DISTINCT FROM CASE WHEN r.status='pending' THEN 1 ELSE r.chargeable END
            OR b.billed_segments IS DISTINCT FROM CASE WHEN r.chargeable=1 THEN r.billing_parts ELSE 0 END
            OR r.chargeable NOT IN (0,1)
            OR (r.status='verifying' AND r.chargeable IS DISTINCT FROM
                CASE WHEN r.api_code=-2 THEN 1 ELSE 0 END)
            OR (r.api_code IN (101,102,103,104,105,109,110,120,-3,-4) AND r.chargeable<>0)
            OR (r.api_code IN (107,108,111,130) AND r.status='failed' AND r.chargeable<>1)
            OR (r.status IN ('sent','delivered') AND r.chargeable<>1)))
    THEN RAISE EXCEPTION 'New submission billing or quota mismatch'; END IF;
END
$check$;
SELECT provider,is_active FROM email_config;
SELECT api_config_id,status,api_code,chargeable,count(*) AS records,
       sum(CASE WHEN status='pending' THEN 1 ELSE chargeable END) AS used,
       sum(chargeable*billing_parts) AS segments,
       sum(chargeable*billing_parts*billing_micros)/1000000.0 AS usd_before_rounding
FROM sms_records WHERE chargeable IS NOT NULL GROUP BY 1,2,3,4 ORDER BY 1,2,3;
SELECT channel_id,code,blocked_until AT TIME ZONE 'UTC' AT TIME ZONE 'America/Caracas' AS until_ve
FROM sms_channel_guard WHERE blocked_until>CURRENT_TIMESTAMP AT TIME ZONE 'UTC';
SELECT count(*) AS new_archived_attempts, count(*) FILTER (WHERE (h.item->>'chargeable')::int=0) AS free
FROM sms_records r CROSS JOIN LATERAL jsonb_array_elements(r.retry_history::jsonb) h(item)
WHERE r.retry_history<>'[]' AND h.item->>'chargeable' IS NOT NULL;
ROLLBACK;
