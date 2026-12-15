-- Compare ceilings for active employees on their current route. No provider calls.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='30s';
WITH staff AS (
    SELECT t.username AS team, lower(trim(t.country)) AS home, COALESCE(b.settings::jsonb,'{}') AS policy,
           COALESCE(p.settings::jsonb,'{}') AS own,
           COALESCE(p.settings::jsonb->>'sms_country',lower(trim(t.country)),'') AS cc,
           u.daily_limit, c.daily_sms_limit,
           (SELECT max(global_daily_sms_limit) FROM team_config) AS global_cap
    FROM users u
    LEFT JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
    LEFT JOIN business_access b ON b.uid=t.id
    LEFT JOIN business_access p ON p.uid=u.id
    LEFT JOIN team_config c ON c.team_admin_id=t.id
    WHERE u.role='team_member' AND u.is_active AND u.deleted_at IS NULL
), limits AS (
    SELECT team, cc,
        COALESCE((own->>'sms')::boolean,true) AND
        (NOT (policy ? 'sms_countries') OR
            ((policy->'sms_countries') ? cc AND
             (COALESCE((policy->>'cross')::boolean,true) OR cc=home))) AS permitted,
        nullif((policy->>'sms_cap')::int,0) AS shared,
        nullif((policy->>('sms_cap_'||cc))::int,0) AS country_cap,
        least(nullif(global_cap,0),nullif(daily_sms_limit,0),
              nullif(daily_limit,0),nullif((own->>'sms_limit')::int,0)) AS retired
    FROM staff
), totals AS (
    SELECT *, least(shared,country_cap,retired) AS old_cap,
              least(shared,country_cap) AS new_cap
    FROM limits
)
SELECT team, cc, permitted, count(*) AS members, coalesce(old_cap,0) AS previous_limit,
       coalesce(shared,0) AS services_total, coalesce(country_cap,0) AS services_country,
       coalesce(new_cap,0) AS new_limit,
       CASE WHEN NOT permitted THEN 'BLOCKED'
            WHEN old_cap IS NOT NULL AND new_cap IS NULL THEN 'NOW_UNLIMITED'
            WHEN new_cap IS NULL THEN 'UNLIMITED'
            WHEN new_cap>old_cap THEN 'INCREASE'
            WHEN retired IS NOT NULL AND (shared IS NULL OR shared>retired) THEN 'SHARED_RELAXED'
            ELSE 'UNCHANGED' END AS impact
FROM totals
GROUP BY team,cc,permitted,old_cap,shared,country_cap,new_cap,retired
ORDER BY team,cc,old_cap;
ROLLBACK;
