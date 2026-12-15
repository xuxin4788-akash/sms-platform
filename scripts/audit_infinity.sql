-- Run via psql. No provider calls, raw CDRs, tokens or credentials in output.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='60s';
SELECT current_timestamp AT TIME ZONE 'America/Caracas' AS now_ve,
       is_active AS mail_active,unit_price FROM email_config;

-- Same host may legitimately serve several countries. Flags are review hints only.
WITH configs AS (
 SELECT country,is_active,provider,voice_scheme,lower(trim(api_domain)) host,
        trim(voice_appid) appid,trim(voice_accesskey) secret,
        voice_appid<>trim(voice_appid) OR voice_accesskey<>trim(voice_accesskey) AS padded
 FROM voice_configs
)
SELECT country,is_active,provider,voice_scheme,
       coalesce(host<>'' AND appid<>'' AND secret<>'',false) AS complete,
       padded, EXISTS (SELECT FROM configs b WHERE b.country<>a.country AND
           b.host=a.host AND b.appid=a.appid AND b.appid<>'') AS shared_host_appid
FROM configs a ORDER BY country;

-- Each source has its own exclusive watermark. Never sum overlapping fetch logs.
WITH f AS (SELECT min(observed_at) ts FROM infinity_bindings)
SELECT p.country,p.first_start-interval '4 hours' first_ve,
       p.through_utc-interval '4 hours' through_ve, f.ts-interval '4 hours' snapshot_ve,
       count(c.call_key) archived,
       count(*) FILTER (WHERE c.started_at<f.ts) before_snapshot,
       count(*) FILTER (WHERE c.started_at>=f.ts) after_snapshot,
       count(*) FILTER (WHERE c.started_at>=f.ts AND c.binding='matched'
           AND c.account_id IS NOT NULL AND c.team_id IS NOT NULL) matched_after,
       count(*) FILTER (WHERE c.started_at>=f.ts AND c.binding='unknown') unknown_after
FROM infinity_progress p CROSS JOIN f LEFT JOIN infinity_cdr c ON c.source=p.source
GROUP BY p.source,p.country,p.first_start,p.through_utc,f.ts ORDER BY 1,2;

-- Compare current inventory to observed extensions, never assign past calls from it.
WITH staff AS (
 SELECT u.id,lower(trim(coalesce(b.voice_country,nullif(u.country,''),t.country))) cc,
        lower(trim(regexp_replace(u.extnumber,'[[:space:]]+',' ','g'))) ext,
        u.is_active AND u.deleted_at IS NULL active,
        u.role='team_member' AND t.id IS NOT NULL eligible
 FROM users u LEFT JOIN business_access b ON b.uid=u.id
 LEFT JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
       AND t.is_active AND t.deleted_at IS NULL
 WHERE trim(u.extnumber)<>''
), pool AS (
 SELECT lower(trim(country)) cc,
        lower(trim(regexp_replace(extnumber,'[[:space:]]+',' ','g'))) ext,assigned_to
 FROM extensions
), calls AS (
 SELECT country cc,extension ext,count(*) total,
        count(*) FILTER (WHERE binding='unknown') no_history,
        count(*) FILTER (WHERE binding='unassigned') unassigned,
        count(*) FILTER (WHERE binding='conflict') conflict,
        count(*) FILTER (WHERE binding='matched') matched
 FROM infinity_cdr GROUP BY 1,2
)
SELECT c.*,p.n pool_rows,p.owner pool_owner,s.n active_accounts,s.uid employee,
       s.inactive,s.other_countries,
       CASE WHEN c.ext='' THEN 'empty_extension'
            WHEN p.n=0 THEN 'missing_pool'
            WHEN p.n>1 THEN 'duplicate_pool'
            WHEN s.n>1 THEN 'multiple_accounts'
            WHEN s.n=0 AND p.owner IS NULL THEN 'free'
            WHEN s.n=0 THEN 'owner_without_active_binding'
            WHEN p.owner IS DISTINCT FROM s.uid THEN 'owner_mismatch'
            WHEN NOT s.eligible THEN 'check_role_or_team'
            ELSE 'ready_now' END AS current_state
FROM calls c
CROSS JOIN LATERAL (
 SELECT count(*) n,min(assigned_to) owner FROM pool WHERE ext=c.ext AND cc=c.cc
) p
CROSS JOIN LATERAL (
 SELECT count(*) FILTER(WHERE active AND cc=c.cc) n,
        min(id) FILTER(WHERE active AND cc=c.cc) uid,
        bool_and(eligible) FILTER(WHERE active AND cc=c.cc) eligible,
        count(*) FILTER(WHERE NOT active AND cc=c.cc) inactive,
        string_agg(DISTINCT coalesce(nullif(cc,''),'?'),',')
           FILTER(WHERE active AND cc IS DISTINCT FROM c.cc) other_countries
 FROM staff WHERE ext=c.ext
) s ORDER BY 1,2;

-- Validate saved IDs and labels against the snapshot in effect at call start.
WITH history AS (
 SELECT observed_at,lead(observed_at) OVER(ORDER BY observed_at) until_utc,
        bindings::jsonb bindings FROM infinity_bindings
), checked AS (
 SELECT c.country,c.binding,c.account_id,c.team_id,c.account_name,c.team_name,
        h.observed_at,h.bindings->(c.country||':'||c.extension) owner
 FROM infinity_cdr c LEFT JOIN history h ON c.started_at>=h.observed_at
       AND (h.until_utc IS NULL OR c.started_at<h.until_utc)
)
SELECT country,binding,count(*) calls,count(DISTINCT account_id) employees,
       count(*) FILTER (WHERE (binding,account_id,account_name,team_id,team_name)
       IS DISTINCT FROM
       (CASE WHEN observed_at IS NULL THEN 'unknown'
             WHEN jsonb_typeof(owner)='array' THEN 'matched'
             WHEN owner='"conflict"'::jsonb THEN 'conflict' ELSE 'unassigned' END,
        CASE WHEN jsonb_typeof(owner)='array' THEN (owner->>0)::integer END,owner->>1,(owner->>2)::integer,owner->>3)) inconsistent
FROM checked GROUP BY 1,2 ORDER BY 1,2;
ROLLBACK;
