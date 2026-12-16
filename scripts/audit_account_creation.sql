-- Aggregate-only production checks. Never create an employee to test a release.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '30s';
DO $$
BEGIN
IF NOT (EXISTS (SELECT 1 FROM email_config)
   AND NOT EXISTS (SELECT 1 FROM email_config WHERE is_active IS DISTINCT FROM false)
   AND NOT EXISTS (SELECT 1 FROM email_records WHERE status='pending')) THEN
    RAISE EXCEPTION '邮箱暂停或待发检查失败，停止';
END IF;
END $$;
\echo '邮箱暂停，无待发记录'
SELECT name, retention_days, is_default FROM user_categories ORDER BY is_default DESC, name;
SELECT u.role, count(*) AS live_accounts,
       count(*) FILTER (WHERE u.category_id IS NULL) AS inherited_default,
       count(*) FILTER (WHERE u.category_id IS NOT NULL AND c.id IS NULL) AS missing_category
FROM users u LEFT JOIN user_categories c ON c.id=u.category_id
WHERE u.deleted_at IS NULL GROUP BY u.role ORDER BY u.role;
-- Database lower() is a screening check; Unicode behavior depends on collation.
SELECT count(*) AS possible_duplicate_groups, coalesce(sum(n),0) AS affected_accounts
FROM (SELECT count(*) AS n FROM users WHERE deleted_at IS NULL
      GROUP BY lower(btrim(username)) HAVING count(*) > 1) AS duplicates;
ROLLBACK;
