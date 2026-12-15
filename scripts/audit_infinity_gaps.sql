-- Incident window ends at the previous exclusive checkpoint, 13:28:39 VE.
-- Never infer a historical owner from today's pool. No provider requests.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '90s';
SELECT now() AT TIME ZONE 'America/Caracas' AS now_ve,
       count(*) AS mail_configs, bool_or(is_active) AS mail_active FROM email_config;

SELECT id,country,is_active,
       trim(coalesce(domain,''))<>'' AS has_domain,
       trim(coalesce(spid,''))<>'' AS has_spid,
       trim(coalesce(api_pwd,''))<>'' AS has_password
FROM sms_api_configs WHERE id=3 OR country IN ('ar','pe','co') ORDER BY id;

-- Compare identifiers without printing credentials or tokens.
SELECT v.country,v.is_active,v.provider,v.voice_scheme,
       trim(coalesce(v.api_domain,''))<>'' AS has_domain,
       trim(coalesce(v.voice_appid,''))<>'' AS has_appid,
       trim(coalesce(v.voice_accesskey,''))<>'' AS has_key,
       v.voice_appid<>trim(v.voice_appid) AS appid_spaces,
       lower(trim(v.api_domain))=lower(trim(m.api_domain)) AS same_domain_as_mx,
       nullif(trim(v.voice_appid),'')=trim(m.voice_appid) AS same_appid_as_mx,
       p.through_utc - interval '4 hours' AS through_ve
FROM voice_configs v LEFT JOIN voice_configs m ON m.country='mx'
LEFT JOIN infinity_progress p ON p.country=v.country AND p.source=
  encode(sha256(convert_to(json_build_array(v.country,lower(trim(v.api_domain)),
         trim(v.voice_appid))::text,'UTF8')),'hex')
ORDER BY v.country;

WITH pool AS (
 SELECT lower(trim(country)) AS cc,
        trim(regexp_replace(lower(extnumber),'[[:space:]]+',' ','g')) AS ext,
        count(*) AS slots,count(assigned_to) AS owners
 FROM extensions GROUP BY 1,2
), evidence AS (
 SELECT c.country,c.extension,c.seconds,c.answered,
        CASE WHEN b.observed_at IS NULL THEN 'no_snapshot'
             WHEN b.entry IS NULL THEN 'absent_at_call'
             ELSE 'review_snapshot' END AS at_call,
        CASE WHEN c.extension='' THEN 'empty_extension'
             WHEN p.slots IS NULL THEN 'missing_in_country'
             WHEN p.slots>1 THEN 'duplicate'
             WHEN p.owners=0 THEN 'free'
             ELSE 'occupied' END AS pool_now,
        CASE jsonb_typeof(latest.bindings::jsonb -> (c.country||':'||c.extension))
             WHEN 'array' THEN 'matched' WHEN 'string' THEN 'conflict'
             ELSE 'absent' END AS latest_binding
 FROM infinity_cdr c
 LEFT JOIN pool p ON p.cc=c.country AND p.ext=c.extension
 LEFT JOIN LATERAL (
   SELECT observed_at,bindings::jsonb -> (c.country||':'||c.extension) AS entry
   FROM infinity_bindings WHERE observed_at<=c.started_at ORDER BY observed_at DESC LIMIT 1
 ) b ON true
 LEFT JOIN (SELECT bindings FROM infinity_bindings ORDER BY observed_at DESC LIMIT 1) latest ON true
 WHERE c.country IN ('pe','ar') AND c.binding='unassigned'
   AND c.started_at>=timestamp '2026-12-15 04:00:00'
   AND c.started_at<timestamp '2026-12-15 17:28:39'
)
SELECT country,extension,at_call,pool_now,latest_binding,count(*) AS calls,
       sum(answered) AS answered,sum(seconds) AS seconds
FROM evidence
GROUP BY GROUPING SETS ((country,extension,at_call,pool_now,latest_binding),(country),())
ORDER BY country,extension,at_call;

-- Later starts separately, including days after the incident. All archived sources.
SELECT (started_at-interval '4 hours')::date AS day_ve,country,binding,
       count(*) AS calls,count(DISTINCT source) AS sources,
       count(*) FILTER (WHERE binding='matched' AND (account_id IS NULL OR team_id IS NULL)) AS broken_match
FROM infinity_cdr
WHERE country IN ('ar','pe','co') AND started_at>=timestamp '2026-12-15 17:28:39'
GROUP BY 1,2,3 ORDER BY 1 DESC,2,3;
ROLLBACK;
