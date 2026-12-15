-- Cross-check immutable archive against platform dial attempts, without disclosing raw IDs.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT current_timestamp AT TIME ZONE 'America/Caracas' now_ve,is_active AS mail_active FROM email_config;
SELECT country,through_utc-interval '4 hours' through_ve,through_utc>first_start advanced
FROM infinity_progress ORDER BY country,through_utc;

WITH first_map AS (
 SELECT observed_at,bindings::jsonb AS b FROM infinity_bindings ORDER BY observed_at LIMIT 1
), bills AS MATERIALIZED (
 SELECT c.source,c.call_key,c.country,c.extension,c.binding,c.account_id,c.started_at,
        trim(c.raw_json::json->>'customuuid') cu,trim(c.raw_json::json->>'uuid') pu,
        CASE WHEN c.started_at<f.observed_at THEN f.b->(c.country||':'||c.extension) END initial
 FROM infinity_cdr c LEFT JOIN first_map f ON true
), attempts AS MATERIALIZED (
 SELECT id,created_by,initiated_at,country,provider,
        lower(trim(regexp_replace(extnumber,'[[:space:]]+',' ','g'))) ext,
        trim(customuuid) cu,trim(provider_uuid) pu
 FROM voice_records
), bill_keys AS (
 SELECT source,call_key,kind,val,count(*) OVER (PARTITION BY kind,val) copies
 FROM bills CROSS JOIN LATERAL (VALUES ('custom',cu),('provider',pu)) k(kind,val)
 WHERE lower(val) NOT IN ('','0','-','none','null')
), local_keys AS (
 SELECT id,kind,val FROM attempts
 CROSS JOIN LATERAL (VALUES ('custom',cu),('provider',pu)) k(kind,val)
 WHERE lower(val) NOT IN ('','0','-','none','null')
), links AS (
 SELECT source,call_key,max(copies) copies,count(DISTINCT id) hits,min(id) rid
 FROM bill_keys LEFT JOIN local_keys USING (kind,val) GROUP BY source,call_key
), evidence AS (
 SELECT b.country,b.extension,b.binding,
        CASE WHEN jsonb_typeof(b.initial)='array' THEN (b.initial->>0)::int END first_map_only,
        u.id employee,
        CASE WHEN l.hits IS NULL THEN 'no_identifier'
             WHEN l.copies>1 OR l.hits>1 THEN 'ambiguous'
             WHEN l.hits=0 THEN 'no_local_call'
             WHEN (lower(b.cu) NOT IN ('','0','-','none','null')
                  AND lower(a.cu) NOT IN ('','0','-','none','null') AND b.cu<>a.cu)
               OR (lower(b.pu) NOT IN ('','0','-','none','null')
                  AND lower(a.pu) NOT IN ('','0','-','none','null') AND b.pu<>a.pu)
                THEN 'id_conflict'
             WHEN a.provider IS DISTINCT FROM 'infin8linx' OR b.extension=''
               OR a.country IS DISTINCT FROM b.country OR a.ext IS DISTINCT FROM b.extension
                THEN 'route_conflict'
             WHEN a.initiated_at IS NULL OR abs(extract(epoch FROM a.initiated_at-b.started_at))>120
                THEN 'time_review'
             WHEN u.role IS DISTINCT FROM 'team_member' OR u.created_at IS NULL
               OR u.created_at>b.started_at OR u.deleted_at<=b.started_at THEN 'employee_review'
             WHEN b.binding='matched' AND b.account_id IS DISTINCT FROM u.id THEN 'snapshot_conflict'
             WHEN b.binding='matched' THEN 'corroborated'
             WHEN b.binding='conflict' THEN 'binding_review'
             WHEN jsonb_typeof(b.initial)='array' AND b.initial->>0<>u.id::text THEN 'first_map_review'
             ELSE 'candidate' END reason
 FROM bills b LEFT JOIN links l USING(source,call_key)
 LEFT JOIN attempts a ON a.id=l.rid LEFT JOIN users u ON u.id=a.created_by
), summary AS (
 SELECT country,extension,binding,reason,first_map_only,
        CASE WHEN reason IN ('corroborated','candidate') THEN employee END dial_employee,
        count(*) calls
 FROM evidence GROUP BY 1,2,3,4,5,6
)
SELECT *,sum(calls) OVER (PARTITION BY country,reason) country_reason_total,
       sum(calls) OVER () archive_total
FROM summary ORDER BY country,extension,binding,reason,dial_employee;
ROLLBACK;
