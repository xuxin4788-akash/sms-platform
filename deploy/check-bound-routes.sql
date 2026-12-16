-- Run before the first cutover, against the old release. Never bind by guess.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='30s';
DO $check$
DECLARE
    r record;
    affected int := 0;
BEGIN
    IF NOT EXISTS (SELECT FROM email_config) OR
       EXISTS (SELECT FROM email_config WHERE is_active IS NOT FALSE) THEN
        RAISE EXCEPTION 'Mail pause not confirmed';
    END IF;
    FOR r IN
        WITH channels AS (
            SELECT id, CASE
                WHEN label IN ('mexico','méxico','méx','mex') THEN 'mx'
                WHEN label IN ('peru','perú','per') THEN 'pe'
                WHEN label IN ('argentina','arg','argent') THEN 'ar'
                WHEN label IN ('colombia','col','colomb') THEN 'co'
                ELSE label END AS cc
            FROM (SELECT id,lower(coalesce(nullif(trim(country),''),trim(name))) label
                  FROM sms_api_configs WHERE is_active AND trim(domain)<>''
                  AND trim(spid)<>'' AND trim(api_pwd)<>'') AS enabled
        ), people AS (
            SELECT u.id, t.username AS team, trim(u.extnumber) AS ext,
                coalesce(p.settings::jsonb,'{}') AS own, coalesce(b.settings::jsonb,'{}') AS parent,
                lower(trim(t.country)) AS home
            FROM users u JOIN users t ON t.id=u.team_creator_id AND t.role='team_admin'
            LEFT JOIN business_access p ON p.uid=u.id
            LEFT JOIN business_access b ON b.uid=t.id
            WHERE u.role='team_member' AND u.is_active AND u.deleted_at IS NULL
        ), routes AS (
            SELECT *,coalesce(own->>'sms_country',own->>'agent_country',home) AS old_sms,
                coalesce(own->>'voice_country',own->>'agent_country',home) AS old_voice
            FROM people
        )
        SELECT team,id,old_sms,old_voice,own,parent,
            (coalesce((own->>'sms')::boolean,true)
             AND (NOT (parent ? 'sms_countries') OR parent->'sms_countries' ? old_sms)
             AND EXISTS (SELECT FROM channels WHERE cc=old_sms AND
                         (own->>'channel_id' IS NULL OR id::text=own->>'channel_id'))
             AND (own->>'channel_id' IS NULL OR NOT (parent ? 'sms_countries'))) AS sms_review,
            (ext<>'' AND coalesce((own->>'voice')::boolean,true) AND
             (NOT (parent ? 'voice_countries') OR
              (SELECT count(*) FROM extensions WHERE assigned_to=routes.id)<>1 OR
              NOT EXISTS (SELECT FROM extensions e WHERE e.assigned_to=routes.id AND
                    lower(trim(e.extnumber))=lower(routes.ext) AND e.country=old_voice))) AS voice_review
        FROM routes ORDER BY team,id
    LOOP
        IF r.sms_review OR r.voice_review THEN
            RAISE NOTICE 'Review team=% member=% SMS=% voice=%', r.team,r.id,
                CASE WHEN r.sms_review THEN coalesce(r.old_sms,'?') ELSE '-' END,
                CASE WHEN r.voice_review THEN coalesce(r.old_voice,'?') ELSE '-' END;
            affected := affected + 1;
        END IF;
    END LOOP;
    IF affected>0 THEN
        RAISE EXCEPTION 'Review % employees before deployment. No data changed.',affected;
    END IF;
    RAISE NOTICE 'Employee route preflight passed. Mail paused.';
END
$check$;
ROLLBACK;
