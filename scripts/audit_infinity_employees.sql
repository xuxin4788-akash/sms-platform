-- All archived routes and dates, including unsynced route progress. Never infer past owners
-- from a later assignment. Only staff and extension IDs, no phone destinations or names.
\set ON_ERROR_STOP on
\pset pager off
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='120s';
SELECT current_timestamp AT TIME ZONE 'America/Caracas' snapshot_ve,
       current_setting('transaction_read_only') read_only,
       (SELECT bool_or(is_active) FROM email_config) mail_active;
SELECT country, first_start-interval '4 hours' first_ve, through_utc-interval '4 hours' through_ve,
       through_utc>first_start advanced FROM infinity_progress ORDER BY country,first_start;

-- Compare all four archived binding fields with the last observation at or before the call.
WITH snapshots AS MATERIALIZED (
    SELECT observed_at,bindings::jsonb AS data FROM infinity_bindings
), latest AS (
    SELECT data FROM snapshots ORDER BY observed_at DESC LIMIT 1
), matched AS (
    SELECT c.*, s.observed_at, b.data->(c.country||':'||c.extension) AS at_call,
           l.data->(c.country||':'||c.extension) AS last_binding,
           CASE c.country WHEN 'ar' THEN 0.18 WHEN 'pe' THEN 0.009
                          WHEN 'co' THEN 0.01 WHEN 'mx' THEN 0.05 END AS rate,
           c.country='co' AND coalesce(trim(c.raw_json::json->>'direction'),'')<>'2' AS excluded
    FROM infinity_cdr c
    LEFT JOIN LATERAL (SELECT observed_at FROM infinity_bindings
                       WHERE observed_at<=c.started_at ORDER BY observed_at DESC LIMIT 1) s ON true
    LEFT JOIN snapshots b ON b.observed_at=s.observed_at
    LEFT JOIN latest l ON true
), checked AS (
    SELECT *,
        CASE WHEN binding='matched' AND account_id IS NOT NULL AND team_id IS NOT NULL
                  AND coalesce(account_name,'')<>'' AND coalesce(team_name,'')<>''
                  AND at_call=jsonb_build_array(account_id,account_name,team_id,team_name)
             THEN 'verified'
             WHEN binding='matched' OR account_id IS NOT NULL OR team_id IS NOT NULL
                  OR account_name IS NOT NULL OR team_name IS NOT NULL THEN 'review'
             WHEN observed_at IS NULL AND binding='unknown' THEN 'before_history'
             WHEN observed_at IS NOT NULL AND at_call IS NULL AND binding='unassigned' THEN 'unassigned'
             WHEN at_call='"conflict"'::jsonb AND binding='conflict' THEN 'conflict'
             ELSE 'review' END AS evidence,
        CASE WHEN rate IS NULL THEN NULL
             WHEN answered<>1 OR seconds<=0 OR excluded THEN 0
             WHEN country='mx' THEN ceil(seconds/60.0)*60 ELSE seconds END AS billed
    FROM matched
), details AS (
    SELECT country, evidence, extension,
           CASE WHEN evidence='verified' THEN team_id END AS team,
           CASE WHEN evidence='verified' THEN account_id END AS employee,
           CASE WHEN jsonb_typeof(last_binding)='array' THEN 'bound'
                WHEN last_binding IS NOT NULL THEN 'conflict'
                WHEN (SELECT count(*) FROM latest)=0 THEN 'no_snapshot'
                ELSE 'no_binding' END AS latest_state,
           seconds,answered,billed,rate,excluded
    FROM checked
)
SELECT CASE WHEN grouping(country)=1 THEN 'TOTAL'
            WHEN grouping(evidence)=1 THEN 'country'
            WHEN grouping(employee)=1 THEN 'team_or_status'
            WHEN grouping(extension)=1 THEN 'employee' ELSE 'extension' END AS level,
       country,evidence,team,employee,extension,latest_state,
       count(*) AS calls,sum(answered) AS answered,sum(seconds) AS seconds,
       sum(billed) AS rated_seconds, round(sum(billed*rate)/60,6) AS preview_usd,
       count(*) FILTER (WHERE evidence='review') AS mismatches,
       count(*) FILTER (WHERE rate IS NULL OR (answered=1 AND seconds>0 AND excluded)) AS no_rate
FROM details
GROUP BY GROUPING SETS ((),(country),(country,evidence,team),
                        (country,evidence,team,employee),(country,evidence,team,employee,extension,latest_state))
HAVING grouping(employee)=1 OR grouping(extension)=0 OR employee IS NOT NULL
ORDER BY country NULLS FIRST,evidence NULLS FIRST,team,employee NULLS FIRST,extension NULLS FIRST;
ROLLBACK;
