-- Applied in the same transaction as the additive schema change.
SET LOCAL search_path=public;
SET LOCAL statement_timeout='30s';
SET LOCAL lock_timeout='5s';
LOCK TABLE email_config, sms_billing_prices, sms_api_configs IN SHARE ROW EXCLUSIVE MODE;
DO $guard$
BEGIN
    IF current_database()<>'sms_platform' OR current_user<>'sms_user'
       OR (SELECT count(*) FROM email_config)<>1
       OR EXISTS(SELECT FROM email_config WHERE is_active IS DISTINCT FROM false)
    THEN RAISE EXCEPTION 'Check DB, operator or mail pause'; END IF;
    IF NOT EXISTS(SELECT FROM system_settings WHERE key='sms_billing_rule_version'
                   AND value='v6-approved-latin-160-spanish-cjk-70')
    THEN RAISE EXCEPTION 'Historical segment recomputation fence missing'; END IF;
    IF NOT EXISTS(SELECT FROM sms_api_configs WHERE id=1 AND is_active AND unit_price=0.004
                  AND (upper(country)='MX' OR (coalesce(country,'')='' AND lower(name)='mexico')))
       OR NOT EXISTS(SELECT FROM sms_api_configs WHERE id=4 AND is_active AND upper(country)='PE'
                     AND unit_price=0.01)
       OR (SELECT count(*) FROM sms_api_configs WHERE upper(country)='PE')<>1
       OR (SELECT count(*) FROM sms_billing_prices WHERE upper(country)='MX' AND is_active)<>1
       OR NOT EXISTS(SELECT FROM sms_billing_prices WHERE upper(country)='MX' AND is_active AND unit_price=0.004)
       OR EXISTS(SELECT FROM sms_billing_prices WHERE upper(country)='PE'
                 AND (unit_price IS DISTINCT FROM 0.01 OR is_active IS DISTINCT FROM true))
       OR (SELECT count(*) FROM sms_billing_prices WHERE upper(country)='PE')>1
    THEN RAISE EXCEPTION 'Unexpected channel or rate. Review MX/PE before cutover'; END IF;
END
$guard$;
-- PE's effective legacy fallback is already 0.0100. Never replace existing rates.
INSERT INTO sms_billing_prices(country,country_name,unit_price,is_active)
SELECT 'PE','Perú',0.0100,true WHERE NOT EXISTS
    (SELECT FROM sms_billing_prices WHERE upper(country)='PE');
