-- PostgreSQL. Counts only, no messages, phone numbers or email addresses.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS now_ve,
       (SELECT bool_or(is_active) FROM email_config) AS mail_active,
       count(*) AS agent_accounts,
       count(*) FILTER (WHERE is_active AND deleted_at IS NULL) AS active_agents
FROM users WHERE role='data_agent';

WITH agents AS (
    SELECT d.id, d.username, t.username AS team, t.id AS team_id,
           CASE WHEN d.deleted_at IS NOT NULL OR NOT d.is_active THEN 'inactive_agent'
                WHEN t.role IS DISTINCT FROM 'team_admin' OR t.is_active IS NOT TRUE
                     OR t.deleted_at IS NOT NULL THEN 'inactive_or_missing_team'
                ELSE 'active' END AS state,
           COALESCE((b.settings::jsonb->>'export')::boolean,true) AS allow_export,
           (SELECT max(h.created_at) FROM access_history h
              WHERE h.subject_id=d.id AND h.team_id=t.id) - interval '4 hours' AS last_change_ve
    FROM users d LEFT JOIN users t ON t.id=d.team_creator_id
    LEFT JOIN business_access b ON b.uid=t.id WHERE d.role='data_agent'
), pairs AS (
    SELECT d.id, a.resource, m.username AS employee,
           (d.state='active' AND a.team_id=d.team_id AND m.role='team_member'
            AND m.team_creator_id=d.team_id AND m.is_active AND m.deleted_at IS NULL) IS TRUE AS valid,
           array_agg(a.capability) AS caps, d.allow_export
    FROM agents d JOIN access_grants a ON a.subject_id=d.id
    LEFT JOIN users m ON m.id::text=a.resource
    WHERE left(a.capability,5)='read_'
    GROUP BY d.id,d.state,d.team_id,d.allow_export,a.team_id,a.resource,
             m.username,m.role,m.team_creator_id,m.is_active,m.deleted_at
), effective AS (
    SELECT id, resource, employee, valid, allow_export,
           valid AND 'read_sms'=ANY(caps) AS sms,
           valid AND 'read_mail'=ANY(caps) AS mail,
           valid AND 'read_voice'=ANY(caps) AS voice,
           'read_sms_detail'=ANY(caps) AS sd, 'read_mail_detail'=ANY(caps) AS md,
           'read_audio'=ANY(caps) AS audio, 'read_export'=ANY(caps) AS csv
    FROM pairs
)
SELECT d.username AS data_agent,d.team,d.state,d.last_change_ve,
       e.employee,e.resource AS member_id,
       CASE WHEN e.resource IS NULL THEN 'no_assignment'
            WHEN NOT e.valid THEN 'invalid_binding'
            WHEN NOT (sms OR mail OR voice) THEN 'no_live_report'
            WHEN sms AND sd AND mail AND md AND voice AND audio
                 AND (NOT e.allow_export OR csv) THEN 'full'
            ELSE 'partial' END AS assignment,
       concat_ws(',',CASE WHEN sms THEN CASE WHEN sd THEN 'sms+detail' ELSE 'sms' END END,
                     CASE WHEN mail THEN CASE WHEN md THEN 'mail+detail' ELSE 'mail' END END,
                     CASE WHEN voice THEN CASE WHEN audio THEN 'local_voice+audio' ELSE 'local_voice' END END,
                     CASE WHEN (sms OR mail OR voice) AND csv AND e.allow_export THEN 'csv' END) AS effective_access
FROM agents d LEFT JOIN effective e ON d.id=e.id
ORDER BY d.username,e.employee;
ROLLBACK;
