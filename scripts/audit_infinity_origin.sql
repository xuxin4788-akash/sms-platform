-- All archived calls. No raw identifiers, contact numbers or inferred owners.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT current_timestamp AT TIME ZONE 'America/Caracas' now_ve,is_active mail_active FROM email_config;
SELECT country,first_start-interval '4 hours' first_ve,through_utc-interval '4 hours' through_ve
FROM infinity_progress ORDER BY country,first_start;

WITH bills AS (
 SELECT c.country,c.binding,trim(c.raw_json::json->>'callmethod') method,
        lower(trim(c.raw_json::json->>'customuuid')) cu,
        lower(trim(c.raw_json::json->>'uuid')) pu
 FROM infinity_cdr c
), breakdown AS (
 SELECT country,binding,
        CASE method WHEN '1' THEN 'internal' WHEN '2' THEN 'manual' WHEN '3' THEN 'api'
        WHEN '4' THEN 'double_call' WHEN '5' THEN 'predictive' WHEN '6' THEN 'ivr_group'
        ELSE 'other_or_missing' END kind,
        count(*) calls,
        count(*) FILTER (WHERE cu NOT IN ('','0','-','none','null')) custom_ids,
        count(*) FILTER (WHERE pu NOT IN ('','0','-','none','null')) provider_ids
 FROM bills GROUP BY 1,2,3
)
SELECT *,sum(calls) OVER () archive_total FROM breakdown ORDER BY 1,2,3;

-- Count each local attempt once, even with overlapping source windows.
WITH local_attempts AS (
 SELECT lower(trim(v.country)) cc,v.created_by,v.initiated_at,
        lower(trim(v.customuuid)) cu,lower(trim(v.provider_uuid)) pu
 FROM voice_records v
 WHERE lower(trim(v.provider))='infin8linx'
 AND EXISTS (SELECT FROM infinity_progress p WHERE p.country=lower(trim(v.country))
             AND v.initiated_at>=p.first_start AND v.initiated_at<p.through_utc)
)
SELECT cc,count(*) attempts,count(created_by) with_creator,
       count(*) FILTER (WHERE cu NOT IN ('','0','-','none','null')) custom_ids,
       count(*) FILTER (WHERE pu NOT IN ('','0','-','none','null')) provider_ids
FROM local_attempts GROUP BY cc ORDER BY cc;

-- Strict full-digit comparison, no suffix or prefix guesses.
-- All possible matches participate in the uniqueness check, including already bound calls.
WITH bills AS (
 SELECT source,call_key,country,extension,started_at,binding,account_id,
        regexp_replace(raw_json::json->>'destnumber','[^0-9]','','g') dst
 FROM infinity_cdr
), links AS (
 SELECT b.source,b.call_key,v.id,v.created_by,
        count(*) OVER (PARTITION BY b.source,b.call_key) bill_hits,
        count(*) OVER (PARTITION BY v.id) attempt_hits
 FROM bills b JOIN voice_records v
 ON lower(trim(v.country))=b.country AND lower(trim(v.provider))='infin8linx'
 AND b.extension<>'' AND lower(trim(v.extnumber))=b.extension
 AND length(b.dst)>=7 AND regexp_replace(v.phone,'[^0-9]','','g')=b.dst
 AND v.initiated_at BETWEEN b.started_at-interval '120 seconds' AND b.started_at+interval '120 seconds'
), single_link AS (
 SELECT source,call_key,bool_or(bill_hits>1 OR attempt_hits>1) ambiguous,min(created_by) uid
 FROM links GROUP BY source,call_key
)
SELECT b.country,b.binding,
       CASE WHEN l.ambiguous THEN 'ambiguous'
            WHEN l.call_key IS NULL THEN 'no_pair'
            WHEN u.role IS DISTINCT FROM 'team_member' OR u.created_at IS NULL
              OR u.created_at>b.started_at OR u.deleted_at<=b.started_at THEN 'owner_review'
            WHEN b.binding='matched' AND b.account_id=u.id THEN 'snapshot_agrees'
            WHEN b.binding IN ('matched','conflict') THEN 'binding_review'
            ELSE 'review_only' END result,
       count(*) calls
FROM bills b LEFT JOIN single_link l USING(source,call_key)
LEFT JOIN users u ON u.id=l.uid GROUP BY 1,2,3 ORDER BY 1,2,3;
ROLLBACK;
