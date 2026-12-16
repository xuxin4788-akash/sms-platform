-- psql variables: agent, team, members (comma-separated IDs). No message or recipient data.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='90s';
SELECT now() AT TIME ZONE 'America/Caracas' AS now_ve,
       bool_or(is_active) AS mail_active FROM email_config;

SELECT EXISTS (SELECT 1 FROM access_grants WHERE subject_id=:'agent'::int AND capability='group_lead') AS group_lead_granted;

WITH bounds AS (
    SELECT date_trunc('day',now() AT TIME ZONE 'America/Caracas')+interval '4 hours' AS lo
), expected AS (
    SELECT DISTINCT unnest(string_to_array(:'members',',')::int[]) AS id
), grants AS (
    SELECT a.resource, a.team_id, a.capability,
           (d.role='data_agent' AND d.is_active AND d.deleted_at IS NULL
            AND d.team_creator_id=t.id AND t.role='team_admin' AND t.is_active
            AND t.deleted_at IS NULL AND m.team_creator_id=t.id AND m.role='team_member'
            AND m.is_active AND m.deleted_at IS NULL) IS TRUE AS valid
    FROM access_grants a
    LEFT JOIN users d ON d.id=a.subject_id
    LEFT JOIN users t ON t.id=a.team_id
    LEFT JOIN users m ON m.id::text=a.resource
    WHERE a.subject_id=:'agent'::int AND a.capability <> 'group_lead'
), required AS (
    SELECT id::text AS resource,:'team'::int AS team_id,capability
    FROM expected CROSS JOIN unnest(ARRAY['read_sms','read_sms_detail','read_mail',
         'read_mail_detail','read_voice','read_audio','read_export']) AS capability
), compared AS (
    SELECT resource, team_id,
           count(*) FILTER (WHERE g.valid) AS effective,
           count(*) FILTER (WHERE r.capability IS NULL) AS extra,
           count(*) FILTER (WHERE r.capability IS NOT NULL AND g.valid IS NOT TRUE) AS missing,
           count(*) FILTER (WHERE NOT g.valid) AS stale,
           bool_or(g.valid AND g.capability='read_sms') AS sms,
           bool_or(g.valid AND g.capability='read_mail') AS mail,
           bool_or(g.valid AND g.capability='read_voice') AS voice
    FROM required r FULL JOIN grants g USING(resource,team_id,capability)
    GROUP BY resource,team_id
), routes AS (
    SELECT p.* FROM infinity_progress p JOIN voice_configs v ON v.country=p.country
      AND p.source=encode(sha256(convert_to(json_build_array(v.country,lower(trim(v.api_domain)),
          trim(v.voice_appid))::text,'UTF8')),'hex')
    WHERE v.is_active AND lower(trim(v.provider))='infin8linx'
      AND trim(v.api_domain)<>'' AND trim(v.voice_appid)<>'' AND trim(v.voice_accesskey)<>''
)
SELECT team_id,resource AS member_id,effective,extra,missing,stale,
    CASE WHEN sms THEN (SELECT count(*) FROM sms_attempts s WHERE s.created_by::text=c.resource
         AND s.created_at>=lo AND s.created_at<lo+interval '1 day') END AS sms_rows,
    CASE WHEN mail THEN (SELECT count(*) FROM email_records e WHERE e.created_by::text=c.resource
         AND e.created_at>=lo AND e.created_at<lo+interval '1 day') END AS mail_rows,
    CASE WHEN voice THEN (SELECT count(*) FROM infinity_cdr x JOIN routes p USING(source,country)
         WHERE x.account_id::text=c.resource AND x.team_id=c.team_id AND x.binding='matched'
           AND trim(x.account_name)<>'' AND trim(x.team_name)<>''
           AND x.started_at>=greatest(lo,p.first_start)
           AND x.started_at<least(lo+interval '1 day',p.through_utc)) END AS infinity_calls
FROM compared c CROSS JOIN bounds ORDER BY team_id,resource;
ROLLBACK;
