-- Run only during the first v1 -> v2 write freeze. Compare legacy columns as a multiset.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT count(*), count(*) FILTER (WHERE COALESCE(to_jsonb(p)->>'stage','confirmed') <> 'confirmed'),
       md5(coalesce(string_agg(md5(jsonb_build_array(id,number,full_name,team_id,lead_id,
            enabled,revision,created_by,created_at)::text),',' ORDER BY id),''))
FROM public.staff_profiles p;
ROLLBACK;
