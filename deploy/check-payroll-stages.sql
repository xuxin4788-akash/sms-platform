SELECT s.team_id, s.code AS stage_code, COUNT(DISTINCT h.account_id) AS account_count
FROM case_stages s
JOIN case_account_stages h ON h.team_id = s.team_id AND h.stage_id = s.id
JOIN users u ON u.id = h.account_id AND u.team_creator_id = s.team_id
WHERE s.client_id IS NULL
  AND h.started_at <= (CURRENT_TIMESTAMP AT TIME ZONE 'UTC')
  AND (h.ended_at IS NULL OR h.ended_at > (CURRENT_TIMESTAMP AT TIME ZONE 'UTC'))
  AND u.role = 'team_member' AND u.is_active = 1 AND u.deleted_at IS NULL
GROUP BY s.team_id, s.code
ORDER BY s.team_id, s.code;
