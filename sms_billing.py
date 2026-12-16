"""Private per-attempt pricing. Public SMS projections never contain rates."""
COLUMNS = (('billing_country','TEXT'), ('billing_micros','BIGINT'), ('billing_parts','INTEGER'), ('chargeable','INTEGER'))


def _attempt_history_sql(postgres):
    if postgres:
        expand = "CROSS JOIN LATERAL jsonb_array_elements(s.retry_history::jsonb) WITH ORDINALITY h(item,n)"
        number = "h.n"
        field = lambda k: f"(h.item->>'{k}')"
        stamp = lambda t: f"CAST(NULLIF({t}, '') AS timestamp)"
    else:
        expand = "CROSS JOIN json_each(s.retry_history) h"
        number = "h.key+1"
        field = lambda k: f"json_extract(h.value, '$.{k}')"
        stamp = lambda t: f"NULLIF({t}, '')"
    previous = f"COALESCE({stamp(field('submitted_at'))},{stamp(field('sent_at'))},s.created_at)"
    retry_from = f"""FROM sms_records s {expand}
        WHERE s.retry_history <> '[]' AND CAST({field('api_code')} AS INTEGER)>0"""
    return previous, number, field, stamp, retry_from


def install_views(execute, postgres):
    attempt_view(execute, postgres)
    attempt_view(execute, postgres, priced=True)


def attempt_view(execute, postgres, priced=False):
    """Only a new reservation opts in. NULL, including old JSON, preserves legacy rules."""
    name = 'sms_billed_attempts' if priced else 'sms_attempts'
    if postgres:
        create = "CREATE OR REPLACE VIEW"
    else:
        # SQLite cannot ALTER a view; DROP+recreate so every deploy re-applies
        # the CURRENT billing CASE instead of keeping a stale definition.
        execute(f"DROP VIEW IF EXISTS {name}")
        create = "CREATE VIEW"
    previous, number, field, stamp, retry_from = _attempt_history_sql(postgres)
    if not priced:
        execute("CREATE INDEX IF NOT EXISTS idx_sms_retries ON sms_records(id) WHERE retry_history <> '[]'")
        execute("CREATE INDEX IF NOT EXISTS idx_sms_attempt_time ON sms_records(COALESCE(submitted_at,sent_at,created_at))")
    # Only the private costing projection includes rates. Public reports select a.*.
    parts = 'COALESCE(billing_parts,billed_segments)' if priced else 'billed_segments'
    live = ', billing_country, billing_micros' if priced else ''
    archived = f", {field('billing_country')}, CAST({field('billing_micros')} AS BIGINT)" if priced else ''
    historical_parts = f"COALESCE(CAST({field('billing_parts')} AS INTEGER),s.billed_segments)" if priced else 's.billed_segments'
    # NULL marks legacy attempts. New snapshots freeze classification independently
    # of later delivery receipts and of any future changes to provider error codes.
    quota = """CASE WHEN chargeable IS NULL AND
                       status IN ('sent','pending','delivered','verifying','failed') THEN 1
                   WHEN status='pending' OR chargeable=1 THEN 1 ELSE 0 END"""
    charge_retry = f"COALESCE(CAST({field('chargeable')} AS INTEGER),1)=1"
    execute(f"""
        {create} {name} AS
        SELECT id, created_by, phone, contact_name, content, request_id, status, msgid,
               api_code, api_msg, api_config_id, dr_state, dr_checked_at, delivered_at, scheduled_at,
               COALESCE(submitted_at,sent_at,created_at) AS created_at,
               COALESCE(submitted_at,sent_at) AS sent_at, 0 AS retry_index,
               CASE WHEN chargeable IS NOT NULL THEN
                         CASE WHEN chargeable=1 AND status<>'pending' THEN {parts} ELSE 0 END
                    WHEN LOWER(COALESCE(api_msg,'')) LIKE '%simulado%'
                         OR (api_code=-1 AND api_msg='API SMS no configurada') THEN 0
                    WHEN status IN ('sent','delivered','failed')
                      OR (status='verifying' AND api_code=-2)
                    THEN {parts} ELSE 0 END AS billed_segments,
               COALESCE(quota_reserved_at,created_at) AS quota_at, quota_country{live}, {quota} AS quota_used
        FROM sms_records
        UNION ALL
        SELECT s.id, s.created_by, s.phone, s.contact_name, s.content, s.request_id, 'failed', '',
               CAST({field('api_code')} AS INTEGER), {field('api_msg')},
               CAST({field('api_config_id')} AS INTEGER), 0, NULL, NULL, NULL,
               {previous}, {previous}, {number}, CASE WHEN {charge_retry} THEN {historical_parts} ELSE 0 END,
               COALESCE({stamp(field('quota_reserved_at'))}, {previous}), {field('quota_country')}{archived}, CASE WHEN {charge_retry} THEN 1 ELSE 0 END
        {retry_from}
    """)


def aggregates(split=True):
    """One grouped scan for frozen amounts and precisely the legacy remainder."""
    filters = {'total': '1=1'}
    if split:
        filters.update(sent="status IN ('sent','delivered')", failed="status='failed'")
    expressions = []
    for key, predicate in filters.items():
        for label, expr in [('legacy', 'CASE WHEN billing_micros IS NULL THEN billed_segments ELSE 0 END'),
                            ('fixed', 'billing_micros * billed_segments')]:
            expressions.append(f'COALESCE(SUM(CASE WHEN {predicate} THEN {expr} END),0) AS {label}_{key}')
    return ', '.join(expressions)


def amounts(row, legacy_price, split=True):
    """Combine before rounding. A mixed-period unit price is display only."""
    data = dict(row)
    result = {}
    for key in (('total','sent','failed') if split else ('total',)):
        legacy = int(data.get('legacy_'+key, 0))
        fixed = int(data.get('fixed_'+key, 0))
        result[key] = legacy * legacy_price + fixed / 1_000_000
    return result


def unit(amount, segments, fallback):
    return round(amount / segments, 6) if segments else fallback
