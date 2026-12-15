-- All archived sources and dates. Independent per-call arithmetic from raw provider fields.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '120s';
SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS snapshot_ve,
       (SELECT bool_or(is_active) FROM email_config) AS mail_active;
WITH rates(country, rate) AS (VALUES ('mx',0.05),('pe',0.009),('ar',0.18),('co',0.01)),
raw AS (
    SELECT country, answered, seconds, raw_json::jsonb AS j,
           CASE WHEN binding='matched' AND account_id IS NOT NULL AND team_id IS NOT NULL
                AND COALESCE(account_name,'')<>'' AND COALESCE(team_name,'')<>''
                THEN team_name || ' #' || team_id
                WHEN binding='matched' THEN 'conflict' ELSE binding END AS owner
    FROM infinity_cdr
), detail AS (
    SELECT *, COALESCE(NULLIF(trim(j->>'billsec'),''),'0')::numeric AS duration,
           COALESCE(trim(j->>'answertime'),'')<>'' AS connected,
           country='co' AND COALESCE(trim(j->>'direction'),'')<>'2' AS excluded
    FROM raw
), rated AS (
    SELECT *, CASE WHEN NOT connected OR duration<=0 OR excluded THEN 0
                   WHEN country='mx' THEN ceil(duration/60)*60 ELSE duration END AS billed
    FROM detail
)
SELECT COALESCE(country,'TOTAL') AS country, COALESCE(owner,'*') AS team,
       count(owner) AS calls, count(*) FILTER (WHERE connected) AS answered,
       sum(duration) AS seconds, sum(billed) AS rated_seconds,
       round(sum(billed*rate)/60,6) AS usd,
       count(*) FILTER (WHERE duration<>seconds OR connected::int<>answered) AS raw_mismatches,
       count(*) FILTER (WHERE connected AND duration>0 AND excluded) AS no_direction_rate
FROM rates LEFT JOIN rated USING(country)
GROUP BY GROUPING SETS ((country,owner),(country),())
HAVING grouping(owner)=1 OR count(owner)>0
ORDER BY country,team;
ROLLBACK;
