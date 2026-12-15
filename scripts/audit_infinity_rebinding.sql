-- All archived sources, including calls before the first snapshot. No current user joins.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT now() AT TIME ZONE 'America/Caracas' AS now_ve,
       (SELECT bool_or(is_active) FROM email_config) AS mail_active,
       count(*) AS snapshots,min(observed_at)-interval '4 hours' AS first_ve,
       max(observed_at)-interval '4 hours' AS latest_ve
FROM infinity_bindings;

WITH snapshots AS MATERIALIZED (
    SELECT observed_at,bindings::jsonb AS state FROM infinity_bindings
), evidence AS (
    SELECT c.country,c.started_at,c.extension,c.binding,c.account_id,c.team_id,
           c.account_name,c.team_name,s.observed_at,
           s.state -> (c.country||':'||c.extension) AS entry
    FROM infinity_cdr c LEFT JOIN snapshots s ON s.observed_at=(
        SELECT max(b.observed_at) FROM infinity_bindings b WHERE b.observed_at<=c.started_at
    )
), expected AS (
    SELECT *, CASE WHEN observed_at IS NULL THEN 'unknown'
                   WHEN entry IS NULL THEN 'unassigned'
                   WHEN jsonb_typeof(entry)='array' THEN 'matched'
                   WHEN entry='"conflict"'::jsonb THEN 'conflict'
                   ELSE 'invalid' END AS target
    FROM evidence
), checked AS (
    SELECT *,binding IS DISTINCT FROM target OR target='invalid' OR
       CASE WHEN target='matched' THEN
          account_id IS NULL OR team_id IS NULL OR
          entry IS DISTINCT FROM jsonb_build_array(account_id,account_name,team_id,team_name)
       ELSE num_nonnulls(account_id,account_name,team_id,team_name)>0 END AS mismatch
    FROM expected
)
SELECT (started_at-interval '4 hours')::date AS day_ve,country,target AS expected_status,
       binding AS stored_status,count(*) AS calls,count(*) FILTER (WHERE mismatch) AS mismatches,
       count(*) FILTER (WHERE target<>'matched' AND account_id IS NOT NULL) AS unexpected_owner
FROM checked GROUP BY 1,2,3,4 ORDER BY 1 DESC,2,3,4;

-- Show only keys with an observed transition. Coalesce unrelated snapshot changes.
WITH history AS (
    SELECT observed_at,bindings::jsonb AS state FROM infinity_bindings
), keys AS (
    SELECT DISTINCT jsonb_object_keys(state) AS k FROM history
), timeline AS (
    SELECT k,observed_at,state->k AS entry,
           lag(state->k) OVER (PARTITION BY k ORDER BY observed_at) AS previous
    FROM keys CROSS JOIN history
), changes AS (
    SELECT k,observed_at,entry,
           lead(observed_at) OVER (PARTITION BY k ORDER BY observed_at) AS until_utc,
           count(*) OVER (PARTITION BY k) AS periods
    FROM timeline WHERE previous IS DISTINCT FROM entry OR observed_at=(SELECT min(observed_at) FROM history)
)
SELECT k AS country_ext,observed_at-interval '4 hours' AS from_ve,
       until_utc-interval '4 hours' AS until_ve,
       CASE WHEN entry IS NULL THEN 'unassigned' WHEN jsonb_typeof(entry)='array'
            THEN 'matched' ELSE 'conflict' END AS expected_status,
       entry->>0 AS employee_id,entry->>2 AS team_id,count(c.started_at) AS calls
FROM changes LEFT JOIN infinity_cdr c ON c.country||':'||c.extension=k
    AND c.started_at>=observed_at AND (until_utc IS NULL OR c.started_at<until_utc)
WHERE periods>1 GROUP BY k,observed_at,until_utc,entry ORDER BY k,observed_at;
ROLLBACK;
