-- PostgreSQL. No sessions created, no financial records or credentials returned.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
SELECT CURRENT_TIMESTAMP AT TIME ZONE 'America/Caracas' AS now_ve,
       count(*) AS mail_configs, bool_or(is_active) AS mail_active FROM email_config;

-- Matches business_policy.settlement_rights, get_me and applyRoleSidebar.
WITH settings AS (
    SELECT u.id, u.username AS team,
           u.is_active IS TRUE AND u.deleted_at IS NULL AS active,
           b.uid IS NOT NULL AND b.team_id IS DISTINCT FROM u.id AS owner_mismatch,
           COALESCE(b.settings::jsonb,'{}'::jsonb) AS cfg,
           CASE WHEN COALESCE(u.permissions::text,'')=''
                THEN (SELECT NULLIF(value,'')::jsonb FROM system_settings
                      WHERE key='sidebar.role.team_admin') END AS menu
    FROM users u LEFT JOIN business_access b ON b.uid=u.id
    WHERE u.role='team_admin'
), flags AS (
    SELECT *, COALESCE(cfg->'cost','true'::jsonb)='true'::jsonb AS cost,
           COALESCE(cfg->'settlement','false'::jsonb)='true'::jsonb AS settlement
    FROM settings
), access AS (
    SELECT *, active AND NOT owner_mismatch AND cost AND settlement AS can_view,
           CASE WHEN jsonb_typeof(menu)='array' THEN menu ? 'settlement'
                ELSE NULL END AS role_menu_selected
    FROM flags
)
SELECT id,team,active,cost,settlement,can_view,
       can_view AND COALESCE(cfg->'export','true'::jsonb)='true'::jsonb AS can_export,
       owner_mismatch,role_menu_selected,
       CASE WHEN NOT active THEN 'inactive'
            WHEN owner_mismatch THEN 'invalid_owner'
            WHEN can_view THEN 'ready'
            ELSE 'denied' END AS entry_status
FROM access ORDER BY active DESC,team;
ROLLBACK;
