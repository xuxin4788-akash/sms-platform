-- Preflight for the transition from cross-gated lists to per-service lists.
-- Invoke with psql -X -v ON_ERROR_STOP=1. No writes or provider calls.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='30s';
DO $check$
DECLARE
    route record;
    affected integer;
    blocked boolean := false;
BEGIN
    IF NOT EXISTS (SELECT FROM email_config) OR
       EXISTS (SELECT FROM email_config WHERE is_active IS NOT FALSE) THEN
        RAISE EXCEPTION 'Mail pause not confirmed';
    END IF;
    FOR route IN
        WITH teams AS (
            SELECT u.id,u.username,lower(trim(coalesce(u.country,''))) AS home,
                   coalesce(b.settings::jsonb,'{}') AS cfg
            FROM users u LEFT JOIN business_access b ON b.uid=u.id
            WHERE u.role='team_admin' AND u.is_active AND u.deleted_at IS NULL
        )
        SELECT t.id,t.username,t.home,ch,cc,
               coalesce((cfg->>'sms_cap')::int,0) AS shared,
               coalesce((cfg->>('sms_cap_'||cc))::int,0) AS cap,
               cfg->>'cross'='false' AND cc<>home AS opened
        FROM teams t CROSS JOIN (VALUES ('sms'),('voice')) AS channels(ch)
        CROSS JOIN LATERAL jsonb_array_elements_text(
            coalesce(cfg->(ch||'_countries'),jsonb_build_array(home))) AS routes(cc)
        WHERE cc<>''
        ORDER BY t.id,ch,cc
    LOOP
        affected := 0;
        IF route.opened THEN
            SELECT count(*) INTO affected FROM users u
            LEFT JOIN business_access p ON p.uid=u.id
            WHERE u.team_creator_id=route.id AND u.role='team_member'
              AND u.is_active AND u.deleted_at IS NULL
              AND coalesce((p.settings::jsonb->>route.ch)::boolean,true)
              AND coalesce(p.settings::jsonb->>(route.ch||'_country'),
                           p.settings::jsonb->>'agent_country',route.home)=route.cc;
            IF affected>0 OR (route.ch='sms' AND route.shared=0 AND route.cap=0) THEN
                blocked := true;
                RAISE WARNING 'Review % % % before release',route.username,route.ch,route.cc;
            END IF;
        END IF;
        RAISE NOTICE '% % % limit=% affected_staff=%',route.username,route.ch,route.cc,
            CASE WHEN route.ch='voice' THEN 'n/a' ELSE
              coalesce(least(nullif(route.cap,0),nullif(route.shared,0))::text,'unlimited') END,affected;
    END LOOP;
    IF blocked THEN
        RAISE EXCEPTION 'Review newly unlimited SMS or restored employee routes. No data changed.';
    END IF;
END $check$;
ROLLBACK;
