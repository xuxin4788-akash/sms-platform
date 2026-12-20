from core.time_utils import ve_day_utc_bounds
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
import sms_billing


def install(app, deps):
    get_db = deps.get_db
    get_sms_unit_price = deps.get_sms_unit_price
    get_country_sms_unit_price = deps.get_country_sms_unit_price

    def get_agent_country(user_id, db=None):
        """Etiqueta de pais del propio agente (mx/co/pe)."""
        own = db is None
        if own:
            db = get_db()
        row = db.execute("SELECT country FROM users WHERE id = ? AND country IS NOT NULL AND country != ''", (user_id,)).fetchone()
        return ((row['country'] if row else '') or '').strip()

    def get_effective_sms_country(user_id, db=None):
        """Pais para precios/ruta de una cuenta.
    Prioridad: pais propio del agente (users.country) > pais por defecto del equipo
    (team_config.country, si existe). Devuelve '' si no hay ninguno."""
        own = db is None
        if own:
            db = get_db()
        c = get_agent_country(user_id, db=db)
        if c:
            return c.upper()
        try:
            cols = {r[1] for r in db.execute("PRAGMA table_info(team_config)").fetchall()} if getattr(db, 'db_type', 'sqlite') != 'postgres' else None
            if cols is None or 'country' in cols:
                team = db.execute("SELECT country FROM team_config WHERE id = 1").fetchone()
                if team and (team['country'] or '').strip():
                    return team['country'].strip().upper()
        except Exception:
            pass
        return ''

    def get_sms_unit_price_for(user_id, db=None):
        """Precio por SMS de una cuenta: precio del pais efectivo; si no, precio global."""
        own = db is None
        if own:
            db = get_db()
        price = get_country_sms_unit_price(get_effective_sms_country(user_id, db=db), db=db)
        if price > 0:
            return price
        return get_sms_unit_price(db=db)

    def sms_segments_for_scope(where, params, db=None, group=False):
        """Total billable SMS segments for a scope. Reads the stored
    `billed_segments` column (computed once at send time and backfilled for
    historical rows) via SUM, so dashboards stay fast even on large tables.
    When group=True returns {created_by: segments}."""
        own = db is None
        if own:
            db = get_db()
        # Billing/cost never counts simulated sends (provider was not configured);
        # this keeps segment totals aligned with the carrier reconciliation panel.
        _BILLING_REAL_ONLY = "LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'"

        if group:
            rows = db.execute(
                f"SELECT created_by, COALESCE(SUM(billed_segments),0) AS segs "
                f"FROM sms_attempts WHERE ({where}) AND {_BILLING_REAL_ONLY} GROUP BY created_by",
                params
            ).fetchall()
            return {r['created_by']: int(r['segs'] or 0) for r in rows}
        row = db.execute(
            f"SELECT COALESCE(SUM(billed_segments),0) AS segs FROM sms_attempts "
            f"WHERE ({where}) AND {_BILLING_REAL_ONLY}",
            params
        ).fetchone()
        return int(row['segs'] or 0)


    def _unassigned_sms_price(db):
        # Historical pool, provider config 1 (Rileci), no account to charge.
        cfg = db.execute("SELECT country FROM sms_api_configs WHERE id=1").fetchone()
        if cfg and (cfg['country'] or '').strip():
            price = get_country_sms_unit_price(cfg['country'].strip().upper(), db=db)
            if price > 0:
                return price
        return get_sms_unit_price(db)


    def sms_cost_for_scope(where, params, db=None):
        db = db or get_db()
        rows = db.execute(f"""SELECT created_by, {sms_billing.aggregates(False)}
            FROM sms_billed_attempts WHERE ({where})
            AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%' GROUP BY created_by""", params).fetchall()
        price = _make_sms_price_resolver(db)
        return round(sum(sms_billing.amounts(r, price(r['created_by']) if r['created_by']
                         else _unassigned_sms_price(db), False)['total'] for r in rows), 2)


    def sms_segment_breakdown_grouped(user_ids, date_filter_sql, date_params, db=None):
        """Return {uid: {'total':n,'sent':n,'failed':n}} billable segments per user."""
        own = db is None
        if own:
            db = get_db()
        result = {}
        if not user_ids:
            return result
        ph = ','.join('?' * len(user_ids))
        rows = db.execute(
            f"SELECT created_by, "
            f"COALESCE(SUM(billed_segments),0) AS total, "
            f"COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS sent, "
            f"COALESCE(SUM(CASE WHEN status='failed' THEN billed_segments ELSE 0 END),0) AS failed, {sms_billing.aggregates()} "
            f"FROM sms_billed_attempts WHERE created_by IN ({ph}) {date_filter_sql} "
            f"AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%' GROUP BY created_by",
            list(user_ids) + list(date_params)
        ).fetchall()
        for r in rows:
            result[r['created_by']] = {
                **{k: int(v) for k,v in dict(r).items() if k.startswith(('fixed_', 'legacy_'))},
                'total': int(r['total'] or 0),
                'sent': int(r['sent'] or 0),
                'failed': int(r['failed'] or 0),
            }
        return result


    def _date_range_sql(column, date_from, date_to):
        """Sargable date-window predicate usable on both SQLite (created_at stored
    as ISO TEXT) and PostgreSQL (TIMESTAMP): `column >= from` / `column < to+1d`.

    The old `date(column) >= ?` form wraps the column in a function, which
    defeats the created_at index and forces a full table scan per stats query.
    On production-size sms_records the Todos los Equipos page ran ~7 such scans
    PER team unit and blew past nginx's proxy timeout (HTTP 504).

    Bounds are expressed in Venezuela local days (UTC-4): a caller-provided
    YYYY-MM-DD means that local calendar day, converted to naive-UTC window
    [day 04:00, next day 04:00). Falls back to the date() form for unparseable
    input (previous behavior: the DB would raise on a bad date string)."""
        sql, params = '', []
        _lo_ru, _hi_ru = ve_day_utc_bounds(date_from, date_to)
        if date_from:
            try:
                datetime.strptime(date_from, '%Y-%m-%d')
                sql += f' AND {column} >= ?'
                params.append(_lo_ru)
            except (ValueError, TypeError):
                sql += f' AND date({column}) >= ?'
                params.append(date_from)
        if date_to:
            try:
                nxt = (datetime.strptime(date_to, '%Y-%m-%d')
                       + timedelta(hours=4) + timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
                sql += f' AND {column} < ?'
                params.append(nxt)
            except (ValueError, TypeError):
                sql += f' AND date({column}) <= ?'
                params.append(date_to)
        return sql, params


    def _make_sms_price_resolver(db):
        """Request-scoped per-account SMS unit-price resolver.

    Same semantics as get_sms_unit_price_for() (own users.country, else the
    team_config default country, else the global price), but bulk-loads
    users.country and both price sources once per request."""
        users_country = {}
        for r in db.execute("SELECT id, country FROM users").fetchall():
            c = (r['country'] or '').strip()
            if c:
                users_country[r['id']] = c.upper()
        team_default = ''
        try:
            t = db.execute("SELECT country FROM team_config WHERE id = 1").fetchone()
            if t and (t['country'] or '').strip():
                team_default = t['country'].strip().upper()
        except Exception:
            pass
        # First row by id in each source, billing prices before provider defaults.
        country_price = {}
        for source in ('sms_billing_prices WHERE is_active=1', 'sms_api_configs'):
            seen = set()
            for row in db.execute(f"SELECT country, unit_price FROM {source} ORDER BY id").fetchall():
                code = (row['country'] or '').upper()
                if code in seen or code in country_price:
                    continue
                seen.add(code)
                try:
                    country_price[code] = round(float(row['unit_price']), 6)
                except (ValueError, TypeError):
                    continue
        global_price = get_sms_unit_price(db)

        def price_for(uid):
            c = users_country.get(uid, '') or team_default
            price = country_price.get(c, 0) if c else 0
            return price if price > 0 else global_price
        return price_for


    return SimpleNamespace(
        get_agent_country=get_agent_country,
        get_effective_sms_country=get_effective_sms_country,
        get_sms_unit_price_for=get_sms_unit_price_for,
        sms_segments_for_scope=sms_segments_for_scope,
        _unassigned_sms_price=_unassigned_sms_price, sms_cost_for_scope=sms_cost_for_scope,
        sms_segment_breakdown_grouped=sms_segment_breakdown_grouped,
        _date_range_sql=_date_range_sql, _make_sms_price_resolver=_make_sms_price_resolver,
    )
