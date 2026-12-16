BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='45s';
DO $check$
BEGIN
    IF (SELECT count(*) FROM email_config WHERE is_active IS FALSE)<>1
       OR EXISTS(SELECT FROM email_config WHERE is_active IS DISTINCT FROM false)
       OR NOT EXISTS(SELECT FROM sms_billing_prices WHERE upper(country)='MX' AND is_active AND unit_price=0.004)
       OR NOT EXISTS(SELECT FROM sms_billing_prices WHERE upper(country)='PE' AND is_active AND unit_price=0.01)
    THEN RAISE EXCEPTION 'Mail pause or country rates inconsistent'; END IF;
    IF EXISTS (SELECT FROM sms_billed_attempts WHERE billing_micros IS NOT NULL AND
            (billing_country IS NULL OR billing_micros<0 OR
             (api_config_id=4 AND (billing_country<>'pe' OR billing_micros<>10000)) OR
             (api_config_id=1 AND (billing_country<>'mx' OR billing_micros<>4000))))
    THEN RAISE EXCEPTION 'Unexpected new SMS price'; END IF;
END
$check$;
SELECT upper(country) AS country,unit_price,is_active FROM sms_billing_prices
WHERE upper(country) IN ('MX','PE');
SELECT u.id, u.country AS account_country, c.id AS channel, c.country AS channel_country,
       p.unit_price AS next_rate, b.settings::jsonb->>'sms_cap_pe' AS pe_cap
FROM users u JOIN business_access a ON a.uid=u.id
JOIN business_access b ON b.uid=u.team_creator_id
JOIN sms_api_configs c ON c.id::text=a.settings::jsonb->>'channel_id'
JOIN sms_billing_prices p ON upper(c.country)=upper(p.country) AND p.is_active
WHERE u.is_active AND u.deleted_at IS NULL AND c.id=4 ORDER BY u.id;
SELECT billing_country, billing_micros, count(*) AS attempts, sum(billed_segments) AS segments,
       sum(billing_micros*billed_segments)/1000000.0 AS usd_before_rounding
FROM sms_billed_attempts WHERE billing_micros IS NOT NULL GROUP BY 1,2;
SELECT created_by,api_code,dr_state,status,billing_micros,count(*) AS attempts,
       sum(billed_segments) AS segments, max(created_at) AS last_utc
FROM sms_billed_attempts WHERE api_config_id=4
 AND created_at >= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')-interval '7 days'
GROUP BY 1,2,3,4,5 ORDER BY 1,2;
SELECT provider,is_active FROM email_config;
ROLLBACK;
