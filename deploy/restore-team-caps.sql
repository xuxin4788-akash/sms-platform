-- Execute with psql -1 -v ON_ERROR_STOP=1. No DDL, no history rewrites.
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '20s';
DO $restore$
DECLARE
    target record;
    prior jsonb;
    updated jsonb;
    field text;
BEGIN
    LOCK TABLE email_config IN SHARE MODE;
    IF (SELECT count(*) FROM email_config) <> 1 OR
       EXISTS (SELECT FROM email_config WHERE is_active IS NOT FALSE) THEN
        RAISE EXCEPTION 'Expected one paused email configuration';
    END IF;
    FOR target IN SELECT * FROM (VALUES
        (121,'AK-AGR','ar',30), (165,'PACHUCA-MX','mx',100)
    ) AS teams(uid,login,cc,cap) LOOP
        PERFORM 1 FROM users WHERE id=target.uid AND username=target.login
            AND lower(country)=target.cc AND role='team_admin'
            AND is_active AND deleted_at IS NULL FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Unexpected team %',target.login; END IF;
        SELECT settings::jsonb INTO prior FROM business_access
            WHERE uid=target.uid AND team_id=target.uid FOR UPDATE;
        IF NOT FOUND THEN
            IF EXISTS (SELECT FROM business_access WHERE uid=target.uid) THEN
                RAISE EXCEPTION 'Owner mismatch %',target.login;
            END IF;
            prior := '{}'::jsonb;
        END IF;
        field := 'sms_cap_' || target.cc;
        IF jsonb_typeof(prior) IS DISTINCT FROM 'object'
           OR coalesce(prior->'sms_cap','0') <> '0'::jsonb
           OR (prior ? 'sms_countries' AND NOT (prior->'sms_countries' @> jsonb_build_array(target.cc))) THEN
            RAISE EXCEPTION 'Unexpected SMS settings %',target.login;
        END IF;
        IF prior->field = to_jsonb(target.cap) THEN
            RAISE NOTICE '% already at %',target.login,target.cap;
            CONTINUE;
        END IF;
        IF coalesce(prior->field,'0') <> '0'::jsonb OR EXISTS (
            SELECT FROM access_history WHERE subject_id=target.uid
            AND current_grants::jsonb->field = to_jsonb(target.cap)
        ) THEN RAISE EXCEPTION 'Quota changed since review %',target.login; END IF;
        updated := prior || jsonb_build_object(field,target.cap);
        INSERT INTO business_access(uid,team_id,settings)
            VALUES(target.uid,target.uid,updated::text)
            ON CONFLICT(uid) DO UPDATE SET settings=excluded.settings
            WHERE business_access.team_id=target.uid AND business_access.settings::jsonb=prior;
        IF NOT FOUND THEN RAISE EXCEPTION 'Concurrent change %',target.login; END IF;
        INSERT INTO access_history(actor_id,subject_id,team_id,previous,current_grants)
            VALUES(0,target.uid,target.uid,prior::text,updated::text);
        RAISE NOTICE '% % = %',target.login,field,target.cap;
    END LOOP;
END $restore$;
