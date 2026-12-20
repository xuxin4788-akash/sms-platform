-- Optional owner-only preparatory migration. No grants or row rewrites.
BEGIN;
SET LOCAL lock_timeout = '5s';
DO $$
DECLARE item record;
BEGIN
    FOR item IN SELECT table_schema, table_name, column_name FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND data_type = 'character varying'
          AND (table_name, column_name) IN (
              ('sms_api_configs','api_pwd'), ('voice_configs','voice_accesskey'),
              ('voice_configs','voice_token'), ('email_config','password'),
              ('email_config','smtp_password'), ('email_config','imap_password'))
        ORDER BY table_name, column_name
    LOOP
        EXECUTE format('ALTER TABLE %I.%I ALTER COLUMN %I TYPE text',
                       item.table_schema, item.table_name, item.column_name);
    END LOOP;
END $$;
COMMIT;
