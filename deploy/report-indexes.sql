-- PostgreSQL 16. Run with psql in autocommit mode, never in app startup.
\set ON_ERROR_STOP on
SET lock_timeout = '5s';
SET statement_timeout = '20min';
SET search_path = public, pg_catalog;
SELECT 1 AS paused WHERE EXISTS (SELECT FROM email_config)
 AND NOT EXISTS (SELECT FROM email_config WHERE is_active IS DISTINCT FROM FALSE)
\gset
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_reply_original
    ON email_replies (original_record_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_mail_page
    ON email_records (created_at DESC, id DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_mail_activity
    ON email_records (COALESCE(sent_at, created_at) DESC, id DESC);

-- IF NOT EXISTS alone can silently accept an invalid or differently defined index.
DO $$
DECLARE spec record;
BEGIN
  FOR spec IN SELECT * FROM (VALUES
    ('idx_reply_original','email_replies','(original_record_id)'),
    ('idx_mail_page','email_records','(created_at DESC, id DESC)'),
    ('idx_mail_activity','email_records','(COALESCE(sent_at, created_at) DESC, id DESC)')
  ) AS specs(idx,tbl,keys)
  LOOP
    IF NOT EXISTS (
      SELECT FROM pg_index i
      WHERE i.indexrelid = to_regclass(spec.idx)
        AND i.indrelid = to_regclass(spec.tbl)
        AND i.indisvalid AND i.indisready AND i.indislive
        AND split_part(pg_get_indexdef(i.indexrelid),' USING ',2) = 'btree ' || spec.keys
    ) THEN
      RAISE EXCEPTION 'Check index % before continuing', spec.idx;
    END IF;
    RAISE NOTICE '% OK', spec.idx;
  END LOOP;
END $$;
