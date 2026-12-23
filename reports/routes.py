"""Read-only reporting views, registered without a Blueprint endpoint prefix."""
import io
import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from flask import g, jsonify, request, send_file, session

import access_policy
import business_policy
import infinity_archive
import sms_billing
from core.http_utils import date_range_params
from core.time_utils import REPORT_TZ_CHOICES, _today_range_sql, ve_day_utc_bounds
from . import team_summary


def install(app, deps):
    Alignment = deps.Alignment
    Font = deps.Font
    OPENPYXL_AVAILABLE = deps.OPENPYXL_AVAILABLE
    PatternFill = deps.PatternFill
    ROLE_LABELS = deps.ROLE_LABELS
    Workbook = deps.Workbook
    _archive_reader = deps._archive_reader
    _date_range_sql = deps._date_range_sql
    _email_scope_where = deps._email_scope_where
    _halfhour_bucket_expr = deps._halfhour_bucket_expr
    _log_error = deps._log_error
    _mail_amounts = deps._mail_amounts
    _mail_baseline = deps._mail_baseline
    _mail_micros = deps._mail_micros
    _make_sms_price_resolver = deps._make_sms_price_resolver
    _phone_digits_tail = deps._phone_digits_tail
    _real_infin8linx_rows = deps._real_infin8linx_rows
    _scope_user_ids = deps._scope_user_ids
    _team_scope_owner_id = deps._team_scope_owner_id
    _unassigned_sms_price = deps._unassigned_sms_price
    _utc_to_ve = deps._utc_to_ve
    _voice_binding_valid = deps._voice_binding_valid
    admin_required = deps.admin_required
    email_paused = deps.email_paused
    get_column_letter = deps.get_column_letter
    get_db = deps.get_db
    get_effective_sms_country = deps.get_effective_sms_country
    get_email_config = deps.get_email_config
    get_email_unit_price = deps.get_email_unit_price
    get_sms_unit_price = deps.get_sms_unit_price
    internal_error = deps.internal_error
    is_email_configured = deps.is_email_configured
    is_voice_configured = deps.is_voice_configured
    login_required = deps.login_required
    manager_required = deps.manager_required
    normalize_country = deps.normalize_country
    resolve_voice_config = deps.resolve_voice_config
    sms_segment_breakdown_grouped = deps.sms_segment_breakdown_grouped
    stats_cache_namespace = deps.stats_cache_namespace
    table_columns = deps.table_columns
    tz_date_expr = deps.tz_date_expr

    @app.route('/api/sms/statistics', methods=['GET'])
    @login_required
    @stats_cache_namespace('sms_stats')
    def sms_statistics():
        db = get_db()
        # Optional filters: date range (inclusive, YYYY-MM-DD) and single account
        date_from, date_to = date_range_params()
        user_id = request.args.get('user_id', '').strip()
        # Reconciliation day boundary: 'carrier' (UTC+8, matches Rileci export),
        # 'local' (Venezuela, UTC-4 — same as the operators team), or 'utc'.
        # Defaults to 'local' so every panel shows Venezuelan local time.
        report_tz = request.args.get('report_tz', 'local').strip() or 'local'
        # Optional: specific day whose per-half-hour send series the dashboard
        # shows ("Envios por Hora"). Falls back to the last day of the selected
        # range / today when omitted.
        hourly_date = request.args.get('hourly_date', '').strip()
        rtz_offset = REPORT_TZ_CHOICES.get(report_tz)
        # 'local' maps to None (named business timezone America/Caracas); SQL
        # side resolves it via tz_date_expr, but Python side needs a concrete hour
        # offset for "today"/"now" math: Venezuela is UTC-4 with no DST since 2007.
        _py_offset = -4 if rtz_offset is None else int(rtz_offset or 0)

        # Normalize dates to YYYY-MM-DD when possible
        def _norm_date(v):
            v = (v or '').strip()
            if not v:
                return ''
            m = re.match(r'^(\d{4})-(\d{2})-(\d{2})', v)
            return m.group(0) if m else ''

        date_from = _norm_date(date_from)
        date_to = _norm_date(date_to)
        if date_from and date_to and date_from > date_to:
            date_from, date_to = date_to, date_from

        # Account filter (role scoped; team members can only be themselves)
        account_filter = ''
        account_params = []
        if user_id and (not re.fullmatch(r'[1-9][0-9]{0,9}', user_id) or int(user_id)>2147483647):
            return jsonify(error='Usuario inválido'), 400
        if user_id and g.user['role'] not in ('admin', 'team_admin') and user_id != str(g.user['id']):
            return jsonify(error='Sin permiso para ver este usuario'), 403
        if g.user['role'] in ('admin', 'team_admin') and user_id:
            try:
                uid = int(user_id)
            except (TypeError, ValueError):
                uid = None
            if uid is not None:
                if g.user['role'] == 'team_admin' and uid != g.user['id']:
                    # ensure the chosen user belongs to this team
                    owner = db.execute(
                        "SELECT COUNT(*) AS c FROM users WHERE role<>'staff_member' AND id=? AND (id=? OR team_creator_id=?)",
                        [uid, g.user['id'], g.user['id']]
                    ).fetchone()['c']
                    if not owner:
                        return jsonify({'error': 'Sin permiso para ver este usuario'}), 403
                account_filter = ' AND created_by = ?'
                account_params = [uid]

        # ---------------------------------------------------------------
        # Provider-reconciliation view (carrier-style accounting).
        #  - excludes simulated sends (never reached the provider)
        #  - submitted = api_code=0 AND status NOT IN ('pending','verifying')
        #    (provider accepted the message; pending/verifying rows never counted)
        #  - delivered = status 'delivered' (final DR state=1)
        #  - in_flight = status 'sent' (accepted, DR not yet final)
        #  - pending   = not yet submitted to the provider (or awaiting recovery)
        #  - verifying = outcome unknown (timeout / lost response / missing msgid)
        #  - rejected  = status='failed' AND api_code>0 (provider refused at submit time)
        #  - billing_parts = segments of every evidenced submission, including
        #    refusals, retries and timeouts. Acceptance stays separate. Commercial
        #    language rule (Chinese/Spanish 70/67; English/Indonesian Latin 160/153)
        # Bucketed by business-timezone local day.
        # ---------------------------------------------------------------
        recon = None
        try:
            recon = _sms_reconciliation_block(db, g.user, date_from, date_to, account_filter, account_params, rtz_offset, report_tz)
        except Exception as e:
            recon = {'total': 0, 'submitted': 0, 'delivered': 0, 'in_flight': 0, 'rejected': 0,
                     'failed': 0, 'simulated': 0, 'billing_parts': 0, 'delivery_rate': 0.0,
                     'by_day': [], 'report_tz': report_tz, 'error': 'Error interno del servidor', 'error_id': _log_error(e)}

        # ------------------------------------------------------------------
        # The top KPI cards use the SAME provider-reconciliation numbers as the
        # "Conciliacion con operador" panel, so the dashboard presents one
        # consistent set of figures (previously "Tasa de exito" was in-flight/all
        # and "Total Enviados" dropped delivered rows, giving two contradictory
        # rates on the same screen). "Enviados Hoy" = accepted today in the
        # selected report timezone; without a filter it is today, with a filter it
        # is accepted within that range.
        # ------------------------------------------------------------------
        if date_from or date_to or account_filter:
            top_sent = recon.get('submitted', 0)
            today_total = recon.get('total', 0)
        else:
            tday = (datetime.utcnow() + timedelta(hours=_py_offset)).strftime('%Y-%m-%d')
            today_row = db.execute(
                f"""SELECT
                  COALESCE(SUM(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS accepted,
                  COUNT(*) AS total
                FROM sms_attempts r
                WHERE coalesce(r.api_msg,'') NOT LIKE '%simulado%'
                  AND {tz_date_expr('coalesce(r.sent_at, r.created_at)', rtz_offset)} = ?
                  {_recon_scope_sql(g.user)}{(' AND r.created_by = ?' if account_filter else '')}""",
                [tday] + _recon_scope_params(g.user) + list(account_params)
            ).fetchone()
            top_sent = int(today_row['accepted'] or 0)
            today_total = int(today_row['total'] or 0)

        today_sent = top_sent
        total_sent = recon.get('submitted', 0)
        total_pending = recon.get('in_flight', 0)
        total_failed = recon.get('rejected', 0)
        total_all = recon.get('total', 0)
        success_rate = recon.get('delivery_rate', 0.0)

        # 7-day series on the same reconciliation basis (provider accepted =
        # api_code 0, non-simulated), bucketed by report timezone, so the chart
        # matches the Aceptados card. With an explicit range the recon block
        # already returns every day in it; otherwise show the last 7 days.
        _recon_days = {str(x['date']): int(x['submitted'] or 0) for x in recon.get('by_day', [])}
        if date_from and date_to:
            try:
                _start = datetime.strptime(date_from, '%Y-%m-%d')
                _end = datetime.strptime(date_to, '%Y-%m-%d')
                _span = (_end - _start).days
                if _span > 60:
                    _span, _start = 6, datetime.utcnow() + timedelta(hours=_py_offset) - timedelta(days=6)
                last_7_days = [{'date': (_start + timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                               for i in range(_span + 1)]
            except ValueError:
                last_7_days = []
        elif date_from or date_to:
            _anchor = datetime.strptime(date_to or date_from, '%Y-%m-%d')
            last_7_days = [{'date': (_anchor - timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                           for i in range(6, -1, -1)]
        else:
            _now_tz = datetime.utcnow() + timedelta(hours=_py_offset)
            last_7_days = [{'date': (_now_tz - timedelta(days=i)).strftime('%Y-%m-%d'), 'count': 0}
                           for i in range(6, -1, -1)]
        last_7_days = [
            {'date': d['date'], 'count': int(_recon_days.get(d['date'], 0) or 0)}
            for d in last_7_days
        ]

        # Contacts are role-scoped (team_admin: whole team, member: own). Templates
        # are shared across every account, so that total stays global.
        if g.user['role'] == 'team_member':
            total_contacts = db.execute(
                "SELECT COUNT(*) as count FROM contacts WHERE created_by=?", [g.user['id']]
            ).fetchone()['count']
        elif g.user['role'] == 'team_admin':
            total_contacts = db.execute(
                "SELECT COUNT(*) as count FROM contacts WHERE created_by IN "
                "(SELECT id FROM users WHERE role<>'staff_member' AND (id=? OR team_creator_id=?))",
                [g.user['id'], g.user['id']]
            ).fetchone()['count']
        else:
            total_contacts = db.execute("SELECT COUNT(*) as count FROM contacts").fetchone()['count']

        # Per-half-hour send series for one business day (the line chart below the
        # 7-day bars). Default target day = last non-empty day in last_7_days, else
        # the last day shown (or today). Uses the same reconciliation basis
        # (provider accepted = api_code 0, non-simulated) so the two charts agree.
        hourly = None
        try:
            hday = _norm_date(hourly_date)
            if not hday:
                _with_data = [d['date'] for d in last_7_days if int(d.get('count') or 0) > 0]
                hday = _with_data[-1] if _with_data else last_7_days[-1]['date']
            hourly = _sms_hourly_series(db, g.user, hday, rtz_offset,
                                        account_filter, account_params, report_tz)
        except Exception as e:
            app.logger.exception("hourly series failed (degraded dashboard): %s", e)
            hourly = {'date': None, 'slots': [], 'report_tz': report_tz}

        return jsonify(
            {
            'today_sent': today_sent,
            'today_total': today_total,
            'total_sent': total_sent,
            'total_failed': total_failed,
            'total_pending': total_pending,
            'total_all': total_all,
            'success_rate': round(success_rate, 1),
            'last_7_days': last_7_days,
            'hourly': hourly,
            'reconciliation': recon,
            'filters': {'date_from': date_from, 'date_to': date_to, 'user_id': user_id if account_filter else ''},
            'total_contacts': total_contacts,
            'total_templates': db.execute("SELECT COUNT(*) as count FROM templates").fetchone()['count']
        })


    def _sms_hourly_series(db, user, day, rtz_offset, account_filter='', account_params=None, report_tz='carrier'):
        """48 half-hour buckets (00:00-23:30) of provider-accepted sends for one
    business day, in the requested report timezone. Mirrors the reconciliation
    scope (role scope + optional account filter; simulated rows excluded)."""
        account_params = account_params or []
        scope_sql = _recon_scope_sql(user)
        scope_params = _recon_scope_params(user)
        dtcol = 'coalesce(r.sent_at, r.created_at)'
        rows = db.execute(
            f"""SELECT {_halfhour_bucket_expr(dtcol, rtz_offset)} AS bucket,
                   COUNT(*) AS total,
                   COALESCE(SUM(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted
            FROM sms_attempts r
            WHERE coalesce(r.api_msg,'') NOT LIKE '%simulado%'
              AND {tz_date_expr(dtcol, rtz_offset)} = ?
              {scope_sql}{account_filter}
            GROUP BY 1 ORDER BY 1""",
            [day] + scope_params + list(account_params)
        ).fetchall()
        by_bucket = {int(x['bucket']): (int(x['total'] or 0), int(x['submitted'] or 0)) for x in rows}
        slots = []
        for i in range(48):
            h, m = divmod(i * 30, 60)
            total, submitted = by_bucket.get(i, (0, 0))
            slots.append({'slot': '%02d:%02d' % (h, m), 'total': total, 'count': submitted})
        return {'date': day, 'slots': slots, 'report_tz': report_tz}


    def _recon_scope_sql(user):
        """Role-scoped WHERE fragment over sms_records r for reconciliation cards."""
        if user['role'] == 'team_member':
            return ' AND r.created_by = ?'
        if user['role'] == 'team_admin':
            return " AND (r.created_by IN (SELECT id FROM users WHERE role<>'staff_member' AND (id=? OR team_creator_id=?)))"
        return ''


    def _recon_scope_params(user):
        if user['role'] == 'team_member':
            return [user['id']]
        if user['role'] == 'team_admin':
            return [user['id'], user['id']]
        return []


    def _sms_reconciliation_block(db, user, date_from, date_to, account_filter, account_params, rtz_offset, report_tz):
        """Provider-style reconciliation aggregate. Isolated so a failure here
    degrades only this card and never the whole dashboard response."""
        recon_scope = ''
        recon_acct = ''
        # Some historical rows have sent_at NULL but a valid created_at; fall back
        # so they still bucket onto a real day instead of becoming "None".
        dtcol = "coalesce(r.sent_at, r.created_at)"
        rwhere = ["coalesce(r.api_msg,'') NOT LIKE '%simulado%'"]
        rparams = []
        if date_from:
            rwhere.append(f"{tz_date_expr(dtcol, rtz_offset)} >= ?")
            rparams.append(date_from)
        if date_to:
            rwhere.append(f"{tz_date_expr(dtcol, rtz_offset)} <= ?")
            rparams.append(date_to)
        scope_r_params = []
        if user['role'] == 'team_admin':
            recon_scope = " AND (r.created_by IN (SELECT id FROM users WHERE role<>'staff_member' AND (id=? OR team_creator_id=?)))"
            scope_r_params = [user['id'], user['id']]
        elif user['role'] == 'team_member':
            recon_scope = ' AND r.created_by = ?'
            scope_r_params = [user['id']]
        acct_r_params = list(account_params)
        if account_filter:
            recon_acct = ' AND r.created_by = ?'

        recon_sql = f"""
        SELECT
          count(*) AS total,
          count(CASE WHEN r.billed_segments>0 THEN 1 END) AS billable_attempts,
          count(CASE WHEN r.status='verifying' AND r.billed_segments=0 THEN 1 END) AS unproven,
          coalesce(sum(r.billed_segments),0) AS billing_parts,
          coalesce(sum(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted,
          coalesce(sum(CASE WHEN r.status='delivered' THEN 1 ELSE 0 END),0) AS delivered,
          coalesce(sum(CASE WHEN r.status='sent' THEN 1 ELSE 0 END),0) AS in_flight,
          coalesce(sum(CASE WHEN r.status='failed' AND r.api_code>0 THEN 1 ELSE 0 END),0) AS rejected,
          coalesce(sum(CASE WHEN r.status='failed' THEN 1 ELSE 0 END),0) AS failed,
          coalesce(sum(CASE WHEN r.status='pending' THEN 1 ELSE 0 END),0) AS pending,
          coalesce(sum(CASE WHEN r.status='verifying' THEN 1 ELSE 0 END),0) AS verifying,
          coalesce(sum(CASE WHEN coalesce(r.api_msg,'') LIKE '%simulado%' THEN 1 ELSE 0 END),0) AS simulated
        FROM sms_attempts r
        WHERE {' AND '.join(rwhere)} {recon_scope}{recon_acct}
    """
        recon_row = db.execute(recon_sql, rparams + scope_r_params + acct_r_params).fetchone()
        recon = {
            'billable_attempts': recon_row['billable_attempts'],
            'unproven': recon_row['unproven'],
            'total': recon_row['total'],
            'submitted': recon_row['submitted'],
            'delivered': recon_row['delivered'],
            'in_flight': recon_row['in_flight'],
            'rejected': recon_row['rejected'],
            'failed': recon_row['failed'],
            'pending': recon_row['pending'],
            'verifying': recon_row['verifying'],
            'simulated': recon_row['simulated'],
            'billing_parts': int(recon_row['billing_parts']),
        }
        # Carrier-style success rate = delivered / submitted
        recon['delivery_rate'] = round(recon['delivered'] / recon['submitted'] * 100, 1) if recon['submitted'] else 0.0

        recon_series = db.execute(
            f"""
        SELECT {tz_date_expr(dtcol, rtz_offset)} AS dia,
          count(*) AS total,
          coalesce(sum(CASE WHEN r.api_code=0 AND r.status NOT IN ('pending','verifying') THEN 1 ELSE 0 END),0) AS submitted,
          coalesce(sum(CASE WHEN r.status='delivered' THEN 1 ELSE 0 END),0) AS delivered,
          coalesce(sum(CASE WHEN r.status='sent' THEN 1 ELSE 0 END),0) AS in_flight,
          coalesce(sum(CASE WHEN r.status='failed' AND r.api_code>0 THEN 1 ELSE 0 END),0) AS rejected,
          coalesce(sum(CASE WHEN r.status='pending' THEN 1 ELSE 0 END),0) AS pending,
          coalesce(sum(CASE WHEN r.status='verifying' THEN 1 ELSE 0 END),0) AS verifying,
          coalesce(sum(r.billed_segments),0) AS billing_parts
        FROM sms_attempts r
        WHERE {' AND '.join(rwhere)} {recon_scope}{recon_acct}
        GROUP BY 1 ORDER BY 1
        """,
            rparams + scope_r_params + acct_r_params
        ).fetchall()
        recon['by_day'] = [
            {'date': (None if x['dia'] is None else str(x['dia'])), 'total': x['total'], 'submitted': x['submitted'],
             'delivered': x['delivered'], 'in_flight': x['in_flight'],
             'rejected': x['rejected'], 'pending': x['pending'], 'verifying': x['verifying'],
             'billing_parts': int(x['billing_parts'] or 0)}
            for x in recon_series
        ]
        recon['report_tz'] = report_tz
        return recon

    @app.route('/api/admin/user-usage', methods=['GET'])
    @manager_required
    @stats_cache_namespace('user_usage')
    def get_user_usage():
        """Get per-user SMS Usage statistics. System admin sees all; team admin sees own team."""
        db = get_db()
        date_from, date_to = date_range_params()
        # Build date filter: sargable range form (uses the created_at index).
        # Two variants -- joined queries alias sms_attempts as r; the summary query
        # below is single-table (previously it reused the r.-aliased filter and
        # raised "no such column: r.created_at" whenever a date was passed).
        date_filter, params = _date_range_sql('r.created_at', date_from, date_to)
        date_filter_s, date_params_s = _date_range_sql('created_at', date_from, date_to)
        _price_for = _make_sms_price_resolver(db)
        # Build user filter
        user_filter = ''
        if g.user['role'] == 'team_admin':
            user_filter = ' AND (u.id = ? OR u.team_creator_id = ?)'
            params.extend([g.user['id'], g.user['id']])
        query = f"""
        SELECT
            u.id as user_id,
            u.username,
            u.full_name,
            u.role,
            u.is_active, u.deleted_at,
            u.team_creator_id,
            COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
            COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) as failed,
            COALESCE(SUM(CASE WHEN r.status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) as pending,
            COALESCE(COUNT(r.id), 0) as total,
            MAX(r.created_at) as last_activity
        FROM users u
        LEFT JOIN sms_attempts r ON u.id = r.created_by {date_filter}
        WHERE u.role NOT IN ('hr_recruiter','trainer','staff_member') {user_filter}
        GROUP BY u.id
        ORDER BY total DESC
    """
        # Build user lookup for team affiliation
        user_map = {}
        all_users = db.execute('SELECT id, username, full_name FROM users').fetchall()
        for u in all_users:
            user_map[u['id']] = {'username': u['username'], 'full_name': u['full_name']}

        rows = db.execute(query, params).fetchall()
        # Billable segments per user (commercial language rule), respecting the same
        # date window, so cost is charged per segment and only unsnapshotted attempts use account pricing.
        _uu_seg_scope = {}
        _uu_ids = [r['user_id'] for r in rows]
        if _uu_ids:
            _uu_seg_scope = sms_segment_breakdown_grouped(_uu_ids, date_filter_s, date_params_s, db=db)
        users = []
        for row in rows:
            total = row['total']
            sent = row['sent']
            rate = round((sent / total * 100), 1) if total > 0 else 0
            u_price = _price_for(row['user_id'])
            _seg = _uu_seg_scope.get(row['user_id'], {'total': 0, 'sent': 0, 'failed': 0})
            amount = sms_billing.amounts(_seg, u_price)['total']
            # Team affiliation
            team_affiliation = '-'
            if row['role'] == 'team_member' and row['team_creator_id']:
                creator = user_map.get(row['team_creator_id'])
                if creator:
                    team_affiliation = creator['full_name'] or creator['username']
            users.append({
                'user_id': row['user_id'],
                'username': row['username'],
                'full_name': row['full_name'],
                'role': row['role'],
                'role_label': ROLE_LABELS.get(row['role'], row['role']),
                'is_active': bool(row['is_active']),
                'archived': row['deleted_at'] is not None,
                'team_affiliation': team_affiliation,
                'sent': sent,
                'failed': row['failed'],
                'pending': row['pending'],
                'total': total,
                'billed_segments': _seg['total'],
                'sent_segments': _seg['sent'],
                'failed_segments': _seg['failed'],
                'unit_price': sms_billing.unit(amount, _seg['total'], u_price),
                'total_cost': round(amount, 2),
                'success_rate': rate,
                'last_activity': row['last_activity'] or ''
            })
        # Overall summary - only use date params (not user_filter params).
        # Single-table query: MUST use the unaliased filter (date_filter_s).
        summary_filter = ''
        summary_params = list(date_params_s)
        if g.user['role'] == 'team_admin':
            summary_filter = " AND created_by IN (SELECT id FROM users WHERE role<>'staff_member' AND (id=? OR team_creator_id=?))"
            summary_params.extend([g.user['id'], g.user['id']])
        summary = db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as total_sent,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) as total_failed,
            COALESCE(COUNT(id), 0) as total_all
        FROM sms_attempts WHERE 1=1 {date_filter_s} {summary_filter}
    """, summary_params).fetchone()

        # Team summary: aggregate by team, derived in Python from the per-user rows
        # above. The old implementation ran
        #   ta LEFT JOIN members LEFT JOIN sms_records
        #      ON (r.created_by = ta.id OR r.created_by = m.id)
        # whose OR-join cannot use any index (full scans per team -> 504 behind
        # nginx on large tables) AND counted the team_admin's own records once PER
        # MEMBER ROW, inflating team totals for teams with members. Deriving from
        # the already-fetched rows fixes both.
        team_summary = []
        if g.user['role'] == 'admin':
            for ta in rows:
                if ta['role'] != 'team_admin':
                    continue
                members = [r for r in rows if r['team_creator_id'] == ta['user_id']]
                t_total = (ta['total'] or 0) + sum((m['total'] or 0) for m in members)
                t_sent = (ta['sent'] or 0) + sum((m['sent'] or 0) for m in members)
                t_failed = (ta['failed'] or 0) + sum((m['failed'] or 0) for m in members)
                team_summary.append({
                    'team_name': ta['full_name'] or ta['username'],
                    'team_admin': ta['username'],
                    'member_count': sum(r['deleted_at'] is None for r in [ta, *members]),
                    'total': t_total,
                    'sent': t_sent,
                    'failed': t_failed,
                    'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
                })
            team_summary.sort(key=lambda t: t['total'], reverse=True)
        elif g.user['role'] == 'team_admin':
            # rows are already scoped to self + own members by user_filter.
            t_total = sum((r['total'] or 0) for r in rows)
            t_sent = sum((r['sent'] or 0) for r in rows)
            t_failed = sum((r['failed'] or 0) for r in rows)
            team_summary.append({
                'team_name': g.user['full_name'] or g.user['username'],
                'team_admin': g.user['username'],
                'member_count': sum(r['deleted_at'] is None for r in rows),
                'total': t_total,
                'sent': t_sent,
                'failed': t_failed,
                'rate': round((t_sent / t_total * 100), 1) if t_total > 0 else 0
            })

        return jsonify({
            'users': users,
            'summary': {
                'total_users': sum(r['deleted_at'] is None for r in rows),
                'total_sent': summary['total_sent'] if summary else 0,
                'total_failed': summary['total_failed'] if summary else 0,
                'total_all': summary['total_all'] if summary else 0
            },
            'team_summary': team_summary
        })

    @app.route('/api/admin/unified-stats', methods=['GET'])
    @login_required
    @stats_cache_namespace('unified_stats')
    def get_unified_stats():
        """Get unified statistics with 3 panels: my account, my team, all teams"""
        db = get_db()
        user_id, role = g.user['id'], g.user['role']
        date_from, date_to = date_range_params()
        filter_user_id = request.args.get('user_id', '')  # Account filter

        # Build date filter. One version for single-table queries (no alias),
        # one for JOIN queries using the sms_attempts alias `r`. The range form
        # (>= from / < to+1d) can use idx_sms_attempt_time,
        # unlike the old date() wrapper which forced a full scan per query.
        date_filter, date_params = _date_range_sql('created_at', date_from, date_to)
        date_filter_r, _ = _date_range_sql('r.created_at', date_from, date_to)
        # Request-scoped per-account price resolver (bulk users.country + memoized
        # per-country/global prices); avoids ~4 queries per account.
        _price_for = _make_sms_price_resolver(db)

        # Account filter, validated against the caller's scope:
        #  - admin may pick any account
        #  - team_admin may pick themselves or a member they created
        #  - custom role (data agent) may pick the whole team that created it
        #  - team_member can only ever see their own account
        if role == 'admin':
            scope_rows = db.execute("SELECT id FROM users WHERE role<>'staff_member'").fetchall()
        else:
            vis_ids = _scope_user_ids(user_id, role)
            scope_rows = [] if not vis_ids else db.execute(
                "SELECT id FROM users WHERE id IN ({})".format(','.join(['?'] * len(vis_ids))),
                vis_ids).fetchall()
        scope_ids = {r['id'] for r in scope_rows}

        # Report scopes intentionally retain archived users for historical amounts.
        archived = {r['id'] for r in db.execute("SELECT id FROM users WHERE deleted_at IS NOT NULL").fetchall()}
        filter_uid = None
        if filter_user_id:
            if not re.fullmatch(r'[1-9][0-9]{0,9}', filter_user_id):
                return jsonify(error='Usuario inválido'), 400
            filter_uid = int(filter_user_id)
            if filter_uid not in scope_ids:
                return jsonify(error='Sin permiso para ver este usuario'), 403

        # 1. My Account stats (with optional account filter)
        account_user_id = filter_uid if filter_uid is not None else user_id
        my_account = db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) as sent,
            COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END), 0) as failed,
            COALESCE(SUM(CASE WHEN status IN ('pending','scheduled') THEN 1 ELSE 0 END), 0) as pending,
            COALESCE(COUNT(id), 0) as total
        FROM sms_attempts WHERE created_by = ? {date_filter}
    """, [account_user_id] + date_params).fetchone()

        my_account_price = _price_for(account_user_id)
        _acct_seg = sms_segment_breakdown_grouped([account_user_id], date_filter, date_params, db=db).get(account_user_id, {'total': 0, 'sent': 0, 'failed': 0})
        acct_amount = sms_billing.amounts(_acct_seg, my_account_price)
        my_account_data = {
            'total': my_account['total'] if my_account else 0,
            'sent': my_account['sent'] if my_account else 0,
            'failed': my_account['failed'] if my_account else 0,
            'pending': my_account['pending'] if my_account else 0,
            'billed_segments': _acct_seg['total'],
            'sent_segments': _acct_seg['sent'],
            'failed_segments': _acct_seg['failed'],
            'unit_price': sms_billing.unit(acct_amount['total'], _acct_seg['total'], my_account_price),
            **{k+'_cost': round(v, 2) for k,v in acct_amount.items()},
            'rate': round((my_account['sent'] / my_account['total'] * 100), 1) if my_account and my_account['total'] > 0 else 0
        }

        # 2. My Team stats
        my_team_data = None
        team_owner_id = _team_scope_owner_id(user_id, role)
        can_see_team = role in ('admin', 'team_admin') or team_owner_id is not None
        if can_see_team:
            # Scope of accounts this manager can see, narrowed down to a single
            # account when a valid user_id filter is provided.
            if role == 'admin':
                team_member_rows = db.execute(
                    "SELECT id FROM users WHERE role IN ('team_admin','team_member')"
                ).fetchall()
                team_ids = [r['id'] for r in team_member_rows]
                team_name_default = 'Todos los Equipos'
            elif role == 'team_admin':
                team_member_rows = db.execute(
                    "SELECT id FROM users WHERE id = ? OR (team_creator_id = ? AND role NOT IN ('hr_recruiter','trainer','staff_member'))",
                    (user_id, user_id)
                ).fetchall()
                team_ids = [r['id'] for r in team_member_rows]
                team_name_default = None
                admin_row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
                if admin_row:
                    team_name_default = f"Equipo de {admin_row['username']}"
            else:
                # custom role: the whole team of the team_admin that created it
                team_member_rows = db.execute(
                    "SELECT id FROM users WHERE id = ? OR (team_creator_id = ? AND role NOT IN ('hr_recruiter','trainer','staff_member'))",
                    (team_owner_id, team_owner_id)
                ).fetchall()
                team_ids = [r['id'] for r in team_member_rows]
                if user_id not in team_ids:
                    team_ids.append(user_id)
                oa = db.execute("SELECT username FROM users WHERE id = ?", (team_owner_id,)).fetchone()
                team_name_default = f"Equipo de {oa['username']}" if oa else 'Mi Equipo'

            # Narrow to the selected account if a valid filter was applied.
            if filter_uid is not None and filter_uid not in team_ids:
                return jsonify(error='Usuario fuera del equipo'), 403
            if filter_uid is not None:
                agg_ids = [filter_uid]
            else:
                agg_ids = team_ids
            agg_ph = ','.join('?' * len(agg_ids)) or 'NULL'

            # Reuse the period totals for both panels. Only a system admin needs
            # the full map (the all-teams panel ignores the account selector).
            sms_scope = 'created_by IS NOT NULL' if role == 'admin' else f'created_by IN ({agg_ph})'
            sms_args = [] if role == 'admin' else agg_ids
            sms_by_uid = team_summary.period_sms(db, sms_scope, sms_args, date_filter, date_params)
            member_rows = []
            for u in db.execute(f"""
            SELECT id, username, full_name, role, extnumber, country
            FROM users WHERE id IN ({agg_ph}) ORDER BY username ASC
        """, agg_ids).fetchall():
                row = dict(u)
                row.update(sms_by_uid.get(u['id'], dict(total=0, sent=0, failed=0, pending=0,
                           last_activity=None, seg_total=0, seg_sent=0, seg_failed=0)))
                member_rows.append(row)
            member_rows.sort(key=lambda r: -r['total'])
            team_stats = {k: sum(m[k] for m in member_rows)
                          for k in ('total', 'sent', 'failed', 'pending')}

            team_name = team_name_default or 'Mi Equipo'
            daily_limit = 0
            if role == 'team_admin':
                if not admin_row:
                    admin_row = db.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
                if admin_row:
                    team_name = f"Equipo de {admin_row['username']}"
                daily_limit = business_policy.load(db, user_id).get('sms_cap', 0)
            elif role == 'admin':
                team_name = 'Todos los Equipos'

            # When an account is selected, show that account name in the header.
            if filter_uid is not None:
                fu = db.execute("SELECT username, full_name FROM users WHERE id = ?", (filter_uid,)).fetchone()
                if fu:
                    team_name = fu['full_name'] or fu['username']

            # "Hoy" card: when a date range is applied show sent count within the
            # selected period instead of the real-world today; otherwise today.
            if date_from or date_to:
                today_count = team_stats['total']
            else:
                today_filter_simple = "AND " + _today_range_sql('created_at', db)
                today_row = db.execute(f"""
                SELECT COUNT(*) as cnt FROM sms_attempts
                WHERE created_by IN ({agg_ph}) {today_filter_simple}
            """, agg_ids).fetchone()
                today_count = today_row['cnt'] if today_row else 0

            # Last activity (ignore date filter so the field stays meaningful)
            last_row = db.execute(f"""
            SELECT created_at AS last_at FROM sms_attempts
            WHERE created_by IN ({agg_ph}) AND created_at IS NOT NULL
            ORDER BY created_at DESC LIMIT 1
        """, agg_ids).fetchone()
            last_activity = last_row['last_at'] if last_row and last_row['last_at'] else None

            # Per-account voice (phone) stats: dialed = total calls, answered =
            # completed, talk_time = summed duration of completed calls (seconds).
            v_date_filter, v_date_params = _date_range_sql('v.initiated_at', date_from, date_to)
            voice_member_rows = db.execute(f"""
            SELECT v.created_by AS uid,
                   COUNT(v.id) AS calls,
                   COALESCE(SUM(CASE WHEN v.status='completed' THEN 1 ELSE 0 END), 0) AS answered,
                   COALESCE(SUM(CASE WHEN v.status='completed' THEN COALESCE(v.duration,0) ELSE 0 END), 0) AS talk
            FROM voice_records v
            WHERE v.created_by IN ({agg_ph}) {v_date_filter}
            GROUP BY v.created_by
        """, agg_ids + v_date_params).fetchall()
            voice_by_uid = {r['uid']: r for r in voice_member_rows}
            team_calls = sum((r['calls'] or 0) for r in voice_member_rows)
            team_answered = sum((r['answered'] or 0) for r in voice_member_rows)
            team_talk = sum((r['talk'] or 0) for r in voice_member_rows)

            members = []
            for m in member_rows:
                m_total = m['total'] or 0
                m_sent = m['sent'] or 0
                m_price = _price_for(m['id'])
                amounts = sms_billing.amounts(m, m_price)
                m_seg = {k: int(m['seg_'+k] or 0) for k in ('total','sent','failed')}
                v = voice_by_uid.get(m['id'])
                m_calls = (v['calls'] if v else 0) or 0
                m_answered = (v['answered'] if v else 0) or 0
                m_talk = (v['talk'] if v else 0) or 0
                members.append({
                    'id': m['id'], 'archived': m['id'] in archived,
                    'username': m['username'],
                    'full_name': m['full_name'] or '',
                    'role': m['role'],
                    'extnumber': m['extnumber'] or '',
                    'country': normalize_country(m['country']) if m['country'] else '',
                    'total': m_total,
                    'sent': m_sent,
                    'failed': m['failed'] or 0,
                    'pending': m['pending'] or 0,
                    'billed_segments': m_seg['total'],
                    'sent_segments': m_seg['sent'],
                    'failed_segments': m_seg['failed'],
                    'today': m_total,
                    'unit_price': sms_billing.unit(amounts['total'], m_seg['total'], m_price),
                    'rate': round((m_sent / m_total * 100), 1) if m_total > 0 else 0,
                    'cost': round(amounts['total'], 2), 'amount': amounts['total'],
                    'sent_cost': amounts['sent'], 'failed_cost': amounts['failed'],
                    'calls': m_calls,
                    'answered': m_answered,
                    'talk_time': int(m_talk or 0),
                    'last_activity': m['last_activity'],
                })

            # Team billed segments (sum of each account's segments) for the card.
            team_billed = sum(mm['billed_segments'] for mm in members)
            team_amount = sum(mm.pop('amount') for mm in members)

            # Team card cost = sum of each account's per-country cost (scope+period).
            team_cost = round(sum(mm['cost'] for mm in members), 2)

            my_team_data = {
                'team_name': team_name,
                'member_count': len(set(agg_ids) - archived),
                'total': team_stats['total'],
                'sent': team_stats['sent'],
                'failed': team_stats['failed'],
                'pending': team_stats['pending'],
                'today': today_count,
                'daily_limit': daily_limit,
                'last_activity': last_activity,
                'filtered': bool(date_from or date_to or filter_uid is not None),
                'members': members,
                'billed_segments': team_billed,
                'total_cost': team_cost,
                'calls': team_calls,
                'answered': team_answered,
                'talk_time': int(team_talk or 0),
                'unit_price': sms_billing.unit(team_amount, team_billed, my_account_price),
                'rate': round((team_stats['sent'] / team_stats['total'] * 100), 1) if team_stats['total'] > 0 else 0
            }
        # 3. All Teams stats (admin only).
        #
        # The page lists one row per "team unit": every team_admin becomes a team
        # (the row aggregates that admin plus all members they created). The system
        # admin itself is NOT a separate team -- any SMS the admin sends is counted
        # under their own "Administrador" row in the detail table, so the summary
        # cards always equal the sum of all rows below (including the admin row).
        all_teams_data = None
        all_teams_list = []
        if role == 'admin':
            unit_price = get_sms_unit_price(db)

            all_teams_list = _admin_team_rows(db, sms_by_uid, date_filter_r, date_params, _price_for)

            # Summary cards = sum of every row above (teams + admin).
            all_teams_data = {
                'member_count': sum(t['member_count'] for t in all_teams_list),
                'total': sum(t['total'] for t in all_teams_list),
                'sent': sum(t['sent'] for t in all_teams_list),
                'failed': sum(t['failed'] for t in all_teams_list),
                'billed_segments': sum(t.get('billed_segments', 0) for t in all_teams_list),
                'sent_segments': sum(t.get('sent_segments', 0) for t in all_teams_list),
                'failed_segments': sum(t.get('failed_segments', 0) for t in all_teams_list),
                'today': sum(t['today'] for t in all_teams_list),
                'unit_price': unit_price,
                'total_cost': round(sum(t['total_cost'] for t in all_teams_list), 4),
            }
            all_teams_data['rate'] = round(
                (all_teams_data['sent'] / all_teams_data['total'] * 100), 1
            ) if all_teams_data['total'] > 0 else 0
            # The number of "teams" shown in the badge is the number of team_admin
            # groups (the admin row is not counted as a team).
            all_teams_data['team_count'] = sum(t['unit_role']=='team_admin' for t in all_teams_list)

        # Get users list for filter dropdown
        users_list = []
        if role == 'admin':
            users_list = db.execute("SELECT id, username, full_name FROM users WHERE role IN ('team_admin','team_member') ORDER BY username").fetchall()
        elif role == 'team_admin' or _team_scope_owner_id(user_id, role):
            owner = user_id if role == 'team_admin' else _team_scope_owner_id(user_id, role)
            users_list = db.execute("SELECT id, username, full_name FROM users WHERE id = ? OR (team_creator_id = ? AND role NOT IN ('hr_recruiter','trainer','staff_member')) ORDER BY username", (owner, owner)).fetchall()
        else:
            users_list = [{'id': user_id, 'username': session.get('username', ''), 'full_name': ''}]

        # Convert to dicts
        users_dicts = [{'id': u['id'], 'username': u['username'], 'full_name': u['full_name']} for u in users_list]

        # Precio global por defecto (usado solo cuando un pais no tiene precio propio).
        unit_price = get_sms_unit_price(db)

        # Costes del equipo: suma de los costos por pais de cada cuenta (ya calculados).
        if my_team_data:
            team_members = my_team_data.get('members') or []
            if team_members:
                my_team_data['total_cost'] = round(sum(mm.get('cost', 0) for mm in team_members), 2)
                my_team_data['sent_cost'] = round(sum(mm.pop('sent_cost') for mm in team_members), 2)
                my_team_data['failed_cost'] = round(sum(mm.pop('failed_cost') for mm in team_members), 2)

        # Cost fields are computed inside _build_unit_row for all_teams_list and
        # all_teams_data already includes the summed total_cost. Nothing extra to do.

        return jsonify({
            'my_account': my_account_data,
            'my_team': my_team_data,
            'all_teams': all_teams_data,
            'all_teams_list': all_teams_list,
            'users': users_dicts,
            'unit_price': unit_price
        })

    @app.route('/api/admin/settlement', methods=['GET'])
    @admin_required
    def admin_settlement():
        return _settlement_report()


    @app.get('/api/team/settlement/export-check')
    @manager_required
    def team_export_check():
        # CSV uses the displayed, filtered snapshot. Reauthorize immediately before download.
        if not business_policy.settlement_rights(get_db(), g.user)[1]:
            return jsonify(error='Exportación no autorizada'), 403
        if request.args:
            return jsonify(error='Parámetros no admitidos'), 400
        return jsonify(team_id=g.user['id'])


    @app.route('/api/team/settlement', methods=['GET'])
    @manager_required
    def team_settlement():
        db = get_db()
        view, can_export = business_policy.settlement_rights(db, g.user)
        if not view:
            return jsonify(error='Liquidación no autorizada'), 403
        if set(request.args) - {'date_from', 'date_to'} or any(len(request.args.getlist(k)) != 1 for k in request.args):
            return jsonify(error='Solo se admiten fechas'), 400
        return _settlement_report(g.user['id'], can_export=can_export)


    def _settlement_report(team_scope=None, *, can_export=False):
        """Panel de liquidacion: consumo y facturacion por EQUIPO y por CUENTA,
    cruzando los 3 canales (SMS segmentado, voz, correo) y cargos historicos junto a
    estadisticas de acciones por cuenta. El equipo se determina en el servidor.

    Coste SMS = intentos facturables por tarifa de ruta y saldo histórico por cuenta.
    Coste voz  = SUM(voice_records.price) para llamadas 'completed'.
    Coste mail = correos 'sent' x precio global de correo.
    """
        db = get_db()
        is_pg = getattr(db, 'db_type', 'sqlite') == 'postgres'
        date_from, date_to = date_range_params()

        try:
            for value in (date_from, date_to):
                if value and not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
                    raise ValueError()
            lo, hi = ve_day_utc_bounds(date_from, date_to)
            if lo and hi and lo >= hi:
                raise ValueError()
        except (ValueError, OverflowError):
            return jsonify(error='Fechas de liquidación no válidas'), 400

        # Match the existing billing buckets (leader + members, including archives).
        where = " WHERE role NOT IN ('hr_recruiter','trainer','staff_member')"
        scope_args = []
        if team_scope is not None:
            where = " WHERE (id=? AND role='team_admin') OR (team_creator_id=? AND role='team_member')"
            scope_args = [team_scope, team_scope]
        users = db.execute(
            "SELECT id, username, full_name, role, team_creator_id, country, deleted_at FROM users" +
            where + " ORDER BY id", scope_args
        ).fetchall()

        def _date_cond(alias, col='created_at'):
            """Return (sql, params) filtering expr on the tr's alias + column,
        using the Venezuela local day (UTC-4) converted to naive-UTC bounds
        (half-open [start, next_start), so 23:59:59.999 still counts)."""
            cond, params = '', []
            if team_scope is not None:
                cond = f" AND {alias}.created_by IN (SELECT id FROM users{where})"
                params = list(scope_args)
            _lo_st, _hi_st = ve_day_utc_bounds(date_from, date_to)
            if _lo_st:
                cond += f" AND {alias}.{col} >= ?"; params.append(_lo_st)
            if _hi_st:
                cond += f" AND {alias}.{col} < ?"; params.append(_hi_st)
            return cond, params

        # team_map: user_id -> team_admin user_id (or themselves for admin/team_admin with no parent)
        def _team_of(u):
            return u['team_creator_id'] if (u['team_creator_id'] and u['role'] == 'team_member') else u['id']

        # Build per-account actions: counts of each channel action in window
        acc = {}          # uid -> account agg
        for u in users:
            acc[u['id']] = {
                'user_id': u['id'], 'username': u['username'], 'full_name': u['full_name'],
                'role': u['role'], 'country': (u['country'] or '') if 'country' in u.keys() else '',
                'archived': u['deleted_at'] is not None,
                'team_creator_id': u['team_creator_id'], 'team_id': _team_of(u),
                'sms_total': 0, 'sms_sent': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0,
                'voice_total': 0, 'voice_completed': 0, 'voice_duration': 0, 'voice_cost': 0.0,
                'legacy_cost': 0.0,
                'mail_total': 0, 'mail_sent': 0, 'mail_cost': 0.0, 'total_cost': 0.0,
            }

        # ---- SMS by account ----
        price_for = _make_sms_price_resolver(db)
        sc, sp = _date_cond('sr')
        sms_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END),0) AS sent,
               COALESCE(SUM(billed_segments),0) AS segments,
               COALESCE(SUM(CASE WHEN status IN ('sent','delivered') THEN billed_segments ELSE 0 END),0) AS segments_sent, {sms_billing.aggregates(False)}
        FROM sms_billed_attempts sr
        WHERE sr.billed_segments>0 {sc} AND COALESCE(sr.api_msg,'') NOT LIKE '%simulado%'
        GROUP BY created_by
    """, sp).fetchall()
        unassigned = {'sms_total': 0, 'sms_segments': 0, 'sms_segments_sent': 0, 'sms_cost': 0.0}
        zero_price_segments = 0
        for r in sms_rows:
            if r['created_by'] is None:
                unassigned.update(sms_total=int(r['total']), sms_segments=int(r['segments']),
                                  sms_segments_sent=int(r['segments_sent']),
                                  sms_cost=round(sms_billing.amounts(r, _unassigned_sms_price(db), False)['total'], 2))
                continue
            a = acc.get(r['created_by'])
            if not a:
                continue
            a['sms_total'] = int(r['total'] or 0)
            a['sms_sent'] = int(r['sent'] or 0)
            a['sms_segments'] = int(r['segments'] or 0)
            a['sms_segments_sent'] = int(r['segments_sent'] or 0)
            legacy_price = price_for(r['created_by'])
            if not legacy_price:
                zero_price_segments += int(r['legacy_total'])
            a['sms_cost'] = round(sms_billing.amounts(r, legacy_price, False)['total'], 2)

        # ---- Voice by account (sum price on completed) ----
        vc, vp = _date_cond('vr')
        voice_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),0) AS completed,
               COALESCE(SUM(CASE WHEN status='completed' THEN duration ELSE 0 END),0) AS dur,
               COALESCE(SUM(CASE WHEN status='completed' THEN price ELSE 0 END),0) AS price
        FROM voice_records vr
        WHERE 1=1 {vc}
        GROUP BY created_by
    """, vp).fetchall()
        for r in voice_rows:
            a = acc.get(r['created_by'])
            if not a:
                continue
            a['voice_total'] = int(r['total'] or 0)
            a['voice_completed'] = int(r['completed'] or 0)
            a['voice_duration'] = int(r['dur'] or 0)
            a['voice_cost'] = round(float(r['price'] or 0), 2)

        # Read retired charges only on upgraded databases. Keep the original
        # per-account rounding and fallback for records predating stored costs.
        if {'created_by', 'duration', 'cost', 'created_at', 'outcome'} <= set(table_columns('webphone_records')):
            wc, wp = _date_cond('wr')
            rows = db.execute(f"""
            SELECT created_by, SUM(duration) AS dur, SUM(cost) AS cost
            FROM webphone_records wr
            WHERE outcome='answered' {wc}
            GROUP BY created_by
        """, wp).fetchall()
            prices = {}
            if rows and {'country', 'unit_price', 'is_active', 'id'} <= set(table_columns('webphone_billing_prices')):
                for price in db.execute("SELECT country, unit_price FROM webphone_billing_prices WHERE is_active ORDER BY id").fetchall():
                    prices.setdefault(price['country'].lower(), round(float(price['unit_price'] or 0), 6))
            for row in rows:
                a = acc.get(row['created_by'])
                if not a:
                    continue
                cost = float(row['cost'] or 0)
                if cost <= 0:
                    country = get_effective_sms_country(row['created_by'], db=db)
                    minutes = (max(0, int(row['dur'] or 0)) + 59) // 60
                    cost = minutes * prices.get((country or '').lower(), 0)
                a['legacy_cost'] = round(cost, 2)

        # ---- Email by account (sent only billed) ----
        ec, ep = _date_cond('er')
        mail_rows = db.execute(f"""
        SELECT created_by,
               COUNT(*) AS total,
               COALESCE(SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END),0) AS sent, {_mail_amounts('er')}
        FROM email_records er
        WHERE 1=1 {ec}
        GROUP BY created_by
    """, ep).fetchall()
        baseline = _mail_baseline(db)
        mail_unit = get_email_unit_price()
        for r in mail_rows:
            a = acc.get(r['created_by'])
            if not a:
                continue
            a['mail_total'] = int(r['total'] or 0)
            a['mail_sent'] = int(r['sent'] or 0)
            # Preserve the original floating-point rounding for legacy-only periods.
            if r['legacy_n'] == r['sent']:
                a['mail_cost'] = round(a['mail_sent'] * (baseline / 1000000), 2)
            else:
                a['mail_cost'] = round(_mail_micros(r, baseline) / 1000000, 2)

        # ---- total per account ----
        for a in acc.values():
            a['total_cost'] = round(a['sms_cost'] + a['voice_cost'] + a['legacy_cost'] + a['mail_cost'], 2)

        # Each roll-up uses the posted (rounded) account values. Keep the
        # original team membership rule and expose the residual separately.
        costs = ('sms_cost','voice_cost','mail_cost','legacy_cost','total_cost')
        def rollup(members):
            totals = {k: sum(round(m[k]*100) for m in members)/100 for k in costs}
            for k in ('sms_total','sms_segments','sms_segments_sent','voice_completed','voice_duration','mail_sent'):
                totals[k] = sum(m[k] for m in members)
            totals['member_count'] = sum(not m['archived'] for m in members)
            return totals

        leaders = {u['id']:u for u in users if u['role']=='team_admin'}
        buckets = {uid: [] for uid in leaders}
        separate = []
        for a in acc.values():
            buckets.get(a['team_id'], separate).append(a)
        teams = [dict(team_id=uid, team_name=u['full_name'] or u['username'],
                      team_username=u['username'], **rollup(buckets[uid])) for uid,u in leaders.items()]
        teams.sort(key=lambda t: t['total_cost'], reverse=True)
        outside = rollup(separate)

        if team_scope is not None:
            if len(teams) != 1 or teams[0]['team_id'] != team_scope:
                return jsonify(error='Equipo no disponible'), 403
            basis = infinity_archive.settlement_basis(_archive_reader(), db, lo, hi, team_scope)
            preview = infinity_archive.preview_totals(basis)
            summary = rollup(list(acc.values()))
            preview['combined'] = infinity_archive.combined_preview(preview, summary, teams, {}, {}, team_only=True)
            # Explicit response: no platform review, outside accounts, global pool or activity.
            return jsonify(scope='team', can_export=can_export, teams=teams, accounts=list(acc.values()), summary=summary,
                           infinity_basis=basis, infinity_preview=preview, date_from=date_from, date_to=date_to)

        # ---- action stats per account (counts of performed actions) ----
        # templates are shared platform-wide (no created_by, no owner), so template
        # creation is intentionally NOT counted. "Send-side" actions (sms/voice/
        # mail) come from those records; group creation is counted via contact_groups
        # (which has created_by).
        def _counts_by_owner(table, alias, cond, params):
            q = f"SELECT {alias}.created_by AS u, COUNT(*) AS n FROM {table} {alias} WHERE 1=1 {cond} GROUP BY {alias}.created_by"
            return {r['u']: int(r['n'] or 0) for r in db.execute(q, params).fetchall()}

        gc, gp = _date_cond('gr')
        group_counts = _counts_by_owner('contact_groups', 'gr', gc, gp) if users else {}

        actions = []
        for a in acc.values():
            actions.append({
                'user_id': a['user_id'], 'username': a['username'], 'full_name': a['full_name'],
                'role': a['role'], 'team_id': a['team_id'],
                'sms_sends': a['sms_total'],
                'voice_calls': a['voice_total'],
                'email_sends': a['mail_total'],
                'groups_created': group_counts.get(a['user_id'], 0),
                'total_cost': a['total_cost'],
                'last_action': '',
            })
        actions.sort(key=lambda x: x['total_cost'], reverse=True)

        # ---- summary ----
        summary = {
            'member_count': sum(not a['archived'] for a in acc.values()),
            'sms_total': sum(a['sms_total'] for a in acc.values()),
            'sms_segments': sum(a['sms_segments'] for a in acc.values()),
            'sms_segments_sent': sum(a['sms_segments_sent'] for a in acc.values()),
            'sms_cost': round(sum(a['sms_cost'] for a in acc.values()), 2),
            'voice_completed': sum(a['voice_completed'] for a in acc.values()),
            'voice_duration': sum(a['voice_duration'] for a in acc.values()),
            'voice_cost': round(sum(a['voice_cost'] for a in acc.values()), 2),
            'legacy_cost': round(sum(a['legacy_cost'] for a in acc.values()), 2),
            'mail_sent': sum(a['mail_sent'] for a in acc.values()),
            'mail_cost': round(sum(a['mail_cost'] for a in acc.values()), 2),
            'total_cost': round(sum(a['total_cost'] for a in acc.values()), 2),
        }

        for key, value in unassigned.items():
            summary[key] = round(summary[key] + value, 2)
        summary['total_cost'] = round(summary['total_cost'] + unassigned['sms_cost'], 2)
        summary['unassigned_sms'] = unassigned
        groups = {}
        for account in acc.values():
            code = (account['country'] or '').strip().upper() or 'Sin país'
            groups.setdefault(code, []).append(account)
        by_country = [dict(country=code, **rollup(rows)) for code,rows in sorted(groups.items())]
        pool = {**rollup([]), **unassigned, 'total_cost':unassigned['sms_cost']}
        if unassigned['sms_total']:
            by_country.append(dict(country='Sin asignar', **pool))

        def differences(rows):
            return {k: (sum(round(r[k]*100) for r in rows) - round(summary[k]*100))/100 for k in costs}

        deltas = dict(countries=differences(by_country), teams=differences(teams+[outside,pool]),
                      accounts=differences(list(acc.values())+[pool]))
        review = dict(deltas=deltas, balanced=not any(any(d.values()) for d in deltas.values()),
                      legacy_mail_sent=sum(int(r['legacy_n']) for r in mail_rows if r['created_by'] in acc),
                      legacy_mail_unit=baseline / 1000000,
                      mail_unit=mail_unit, mail_paused=email_paused(get_email_config()),
                      unowned_mail_sent=sum(r['sent'] for r in mail_rows if r['created_by'] not in acc),
                      unowned_calls=sum(r['completed'] for r in voice_rows if r['created_by'] not in acc),
                      zero_price_segments=zero_price_segments)
        basis = infinity_archive.settlement_basis(_archive_reader(), db, lo, hi)
        preview = infinity_archive.preview_totals(basis)
        preview['combined'] = infinity_archive.combined_preview(preview, summary, teams, outside, pool)
        return jsonify({
            'infinity_basis': basis,
            'infinity_preview': preview,
            'review': review, 'outside_teams': outside, 'pool': pool,
            'countries': by_country,
            'teams': teams,
            'accounts': sorted(acc.values(), key=lambda x: x['team_id']),
            'actions': actions,
            'summary': summary,
            'date_from': date_from, 'date_to': date_to,
        })


    def _quality_voice_gaps(db, users, windows, lo, hi):
        """Protect zero-activity decisions for current and historical phone routes."""
        required = {u['id']: set() for u in users}
        for u in users:
            if u['extnumber']:
                required[u['id']].add((u['voice_country'] or '').strip().lower())
        snapshots = db.execute("""SELECT bindings FROM infinity_bindings WHERE
        (observed_at>=? AND observed_at<?) OR observed_at=(
            SELECT MAX(observed_at) FROM infinity_bindings WHERE observed_at<?)""",
            (lo, hi, lo)).fetchall()
        for snapshot in snapshots:
            for key, match in json.loads(snapshot['bindings']).items():
                if isinstance(match, list) and match and match[0] in required:
                    required[match[0]].add(key.split(':', 1)[0])
        start = _utc_to_ve(lo)
        end = _utc_to_ve(datetime.fromisoformat(hi) - timedelta(seconds=1))
        complete = {cc for cc, window in windows.items()
                    if window['start'] <= start and window['end'] >= end}
        return {uid: sorted(countries - complete) for uid,countries in required.items()}


    def _quality_touches(db, routes, contacts, now):
        """Match only the contact owner's activity. Never infer a CDR owner from a number."""
        phones, emails = set(), set()
        for c in contacts:
            if c['_key']:
                phones.add((c['created_by'], c['_key']))
            if c['_email']:
                emails.add((c['created_by'], c['_email']))
        last_phone, last_mail = {}, {}
        cutoff = (now - timedelta(days=180)).isoformat(' ', timespec='seconds')
        until = now.isoformat(' ', timespec='microseconds')

        def collect(cursor, keys, result, normalize):
            while (row := cursor.fetchone()) is not None:
                key = (row['uid'], normalize(row['destination']))
                if key in keys:
                    result[key] = max(result.get(key, ''), _utc_to_ve(row['ts']))

        def matched(table, column, keys):
            # Only group destinations that can match an existing owner/contact.
            # Preserve Python's Unicode normalization: non-ASCII values use a
            # per-owner sentinel and are verified by collect() without SQL folding.
            join = ''
            args = [cutoff, until]
            if db.db_type == 'postgres':
                normalized = (
                    "CASE WHEN translate(r.phone,'0123456789+','')='' THEN right(replace(r.phone,'+',''),10) "
                    "ELSE right(regexp_replace(r.phone, '[^0-9]', '', 'g'), 10) END"
                    if column == 'phone' else
                    "lower(btrim(r.recipient_email, chr(32)||chr(9)||chr(10)||chr(11)||chr(12)||chr(13)||"
                    "chr(28)||chr(29)||chr(30)||chr(31)) COLLATE \"C\")"
                )
                wanted = keys | {(uid, '') for uid, _ in keys}
                join = f"""
                JOIN jsonb_to_recordset(?::jsonb) AS k(owner_id integer, destination_key text)
                  ON k.owner_id=r.created_by AND k.destination_key =
                     CASE WHEN octet_length(r.{column})=length(r.{column})
                          THEN {normalized} ELSE '' END"""
                args.insert(0, json.dumps([dict(owner_id=u, destination_key=d) for u,d in wanted]))
            return db.execute(f"""SELECT r.created_by AS uid, r.{column} AS destination,
                     MAX(r.created_at) AS ts FROM {table} r {join}
                     WHERE r.created_at>=? AND r.created_at<? AND r.created_by IS NOT NULL
                     GROUP BY r.created_by,r.{column}""", args)

        if emails:
            collect(matched('email_records', 'recipient_email', emails), emails, last_mail,
                    lambda value: (value or '').strip().lower())
        if phones:
            collect(matched('sms_attempts', 'phone', phones), phones, last_phone, _phone_digits_tail)
            dest = ("c.raw_json::jsonb->>'destnumber'" if db.db_type == 'postgres'
                    else "json_extract(c.raw_json,'$.destnumber')")
            for cfg in routes:
                collect(db.execute(f"""SELECT c.account_id AS uid,{dest} AS destination,MAX(c.started_at) AS ts
                    FROM infinity_cdr c JOIN infinity_progress p ON p.source=c.source AND p.country=c.country
                    JOIN users u ON u.id=c.account_id AND u.team_creator_id=c.team_id
                    WHERE c.source=? AND c.country=? AND c.binding='matched'
                    AND TRIM(COALESCE(c.account_name,''))<>'' AND TRIM(COALESCE(c.team_name,''))<>''
                    AND c.started_at>=p.first_start AND c.started_at<p.through_utc
                    AND c.started_at>=? AND c.started_at<? GROUP BY c.account_id,{dest}""",
                        (infinity_archive.source(cfg), cfg['country'], cutoff, until)),
                        phones, last_phone, _phone_digits_tail)
        return last_phone, last_mail


    @app.route('/api/admin/work-quality', methods=['GET'])
    @admin_required
    def admin_work_quality():
        """Active members only. Window counts share the employee overview queries."""
        db = get_db()
        date_from, date_to = date_range_params()
        today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
        date_from = date_from or today
        date_to = date_to or today
        if date_from > date_to:
            date_from, date_to = date_to, date_from

        stale_days = min(36500, max(1, request.args.get('stale_days', 7, type=int)))
        team_filter = request.args.get('team', '').strip()
        utc_now = datetime.utcnow()
        now = utc_now - timedelta(hours=4)
        now_s = now.strftime('%Y-%m-%d %H:%M:%S')
        stale_cut = (now - timedelta(days=stale_days)).strftime('%Y-%m-%d %H:%M:%S')
        lo, hi = ve_day_utc_bounds(date_from, date_to)
        routes = _real_infin8linx_rows()
        people, coverage, windows = access_policy.overview_data(
            db, None, None, lo, hi, lambda: routes, False, manager=True, counts_only=True)
        users = db.execute("""SELECT u.id,u.username,u.full_name,u.role,u.team_creator_id,u.extnumber
        FROM users u JOIN users t ON t.id=u.team_creator_id
        WHERE u.role='team_member' AND u.is_active=1 AND u.deleted_at IS NULL
        AND t.role='team_admin' AND t.is_active=1 AND t.deleted_at IS NULL ORDER BY u.id""").fetchall()
        bindings = business_policy.voice_bindings(db)
        users = [dict(dict(u), voice_country=(bindings.get(u['id']) or (None,''))[1])
                 for u in users if u['id'] in people]
        gaps = _quality_voice_gaps(db, users, windows, lo, hi)
        leaders = db.execute("""SELECT id,username,full_name FROM users WHERE role='team_admin'
                         AND is_active=1 AND deleted_at IS NULL ORDER BY id""").fetchall()
        contacts = db.execute("""
        SELECT id, name, phone, email, created_by, next_follow_up_at, follow_up_note
        FROM contacts ORDER BY id
    """).fetchall()
        crows = []
        for c in contacts:
            if c['created_by'] not in people:
                continue
            cd = dict(c)
            v = cd.get('next_follow_up_at')
            if isinstance(v, datetime):
                cd['next_follow_up_at'] = v.strftime('%Y-%m-%d %H:%M:%S')
            elif isinstance(v, str) and '.' in v and len(v.split('.', 1)[0]) == 19:
                cd['next_follow_up_at'] = v.split('.', 1)[0]
            cd['_key'] = _phone_digits_tail(cd.get('phone'))
            cd['_email'] = (cd.get('email') or '').strip().lower()
            crows.append(cd)

        owner_contacts = {}
        for cd in crows:
            owner_contacts.setdefault(cd['created_by'], []).append(cd)

        phone_touch, mail_touch = _quality_touches(db, routes, crows, utc_now)
        accounts = []
        for u in users:
            uid = u['id']
            mcs = owner_contacts.get(uid, [])
            promised_done = overdue = upcoming = no_promise = stale = touched_recent = 0
            overdue_days_max = 0
            overdue_list = []
            last_touch_overall = ''
            for cd in mcs:
                lt = max(phone_touch.get((uid, cd['_key']), ''), mail_touch.get((uid, cd['_email']), ''))
                if lt and lt > last_touch_overall:
                    last_touch_overall = lt
                promise = cd.get('next_follow_up_at') or ''
                if not promise:
                    no_promise += 1
                    bucket = 'no_promise'
                elif promise > now_s:
                    upcoming += 1
                    bucket = 'upcoming'
                elif lt and lt >= promise:
                    promised_done += 1
                    bucket = 'done'
                else:
                    overdue += 1
                    bucket = 'overdue'
                    try:
                        d = (now - datetime.strptime(promise, '%Y-%m-%d %H:%M:%S')).days
                        overdue_days_max = max(overdue_days_max, d)
                    except ValueError:
                        d = 0
                    if len(overdue_list) < 50:
                        overdue_list.append({
                            'contact_id': cd['id'], 'name': cd['name'], 'phone': cd['phone'],
                            'promised_at': promise, 'overdue_days': d,
                            'note': cd.get('follow_up_note') or '',
                        })
                # stale: no touch in stale window
                if not lt or lt < stale_cut:
                    stale += 1
                else:
                    touched_recent += 1

            total_contacts = len(mcs)
            promised_total = promised_done + overdue + upcoming
            overdue_rate = round(overdue / promised_total, 4) if promised_total else 0.0
            stale_rate = round(stale / total_contacts, 4) if total_contacts else 0.0
            metrics = people[uid]
            n_sms, n_voice, n_mail = metrics['sms'], metrics['calls'], metrics['mail']
            actions_total = n_sms + n_voice + n_mail
            pending = actions_total == 0 and bool(gaps[uid])
            inactive = actions_total == 0 and not pending

            # ---- risk grading ----
            if pending:
                risk = 'pending'
            elif inactive or overdue_rate >= 0.3 or (total_contacts > 0 and stale_rate >= 0.5):
                risk = 'red'
            elif overdue > 0 or stale > 0 or upcoming == 0 and total_contacts > 0:
                risk = 'yellow'
            else:
                risk = 'green'

            accounts.append({
                'user_id': uid, 'username': u['username'], 'full_name': u['full_name'],
                'role': u['role'], 'team_id': u['team_creator_id'],
                'pending': pending, 'coverage_gaps': gaps[uid],
                'total_contacts': total_contacts,
                'promised': promised_total, 'promised_done': promised_done,
                'overdue': overdue, 'upcoming': upcoming, 'no_promise': no_promise,
                'overdue_rate': overdue_rate, 'overdue_days_max': overdue_days_max,
                'stale_contacts': stale, 'touched_recent': touched_recent, 'stale_rate': stale_rate,
                'sms_actions': n_sms, 'voice_actions': n_voice,
                'mail_actions': n_mail, 'actions_total': actions_total, 'inactive': inactive,
                'last_touch': last_touch_overall,
                'risk': risk, 'overdue_list': overdue_list,
            })

        id_to_user = {u['id']: u for u in leaders}
        team_choices = []
        for tid in sorted(id_to_user):
            owner = id_to_user.get(tid)
            team_choices.append(dict(team_id=tid, team_name=(owner['full_name'] or owner['username']) if owner else f'Equipo {tid}'))
        if team_filter:
            try:
                tf_id = int(team_filter)
            except ValueError:
                tf_id = -1
            accounts = [a for a in accounts if a['team_id'] == tf_id]

        # ---- team rollup ----
        team_ids = sorted({a['team_id'] for a in accounts})
        teams = []
        for tid in team_ids:
            members = [a for a in accounts if a['team_id'] == tid]
            tu = id_to_user.get(tid)
            total_prom = sum(a['promised'] for a in members)
            total_overdue = sum(a['overdue'] for a in members)
            total_c = sum(a['total_contacts'] for a in members)
            total_stale = sum(a['stale_contacts'] for a in members)
            if any(a['risk'] == 'red' for a in members):
                trisk = 'red'
            elif any(a['pending'] for a in members):
                trisk = 'pending'
            elif any(a['risk'] == 'yellow' for a in members):
                trisk = 'yellow'
            else:
                trisk = 'green'
            teams.append({
                'team_id': tid,
                'team_name': ((tu['full_name'] or tu['username']) if tu else ('Equipo %s' % tid)),
                'accounts': len(members),
                'total_contacts': total_c,
                'promised': total_prom, 'overdue': total_overdue,
                'overdue_rate': round(total_overdue / total_prom, 4) if total_prom else 0.0,
                'stale_contacts': total_stale,
                'stale_rate': round(total_stale / total_c, 4) if total_c else 0.0,
                'actions_total': sum(a['actions_total'] for a in members),
                'risk': trisk,
            })
        teams.sort(key=lambda t: (t['risk'] != 'red', -t['overdue']))

        # ---- summary ----
        tot_prom = sum(a['promised'] for a in accounts)
        tot_overdue = sum(a['overdue'] for a in accounts)
        tot_c = sum(a['total_contacts'] for a in accounts)
        tot_stale = sum(a['stale_contacts'] for a in accounts)
        summary = {
            'accounts': len(accounts),
            'red': sum(1 for a in accounts if a['risk'] == 'red'),
            'yellow': sum(1 for a in accounts if a['risk'] == 'yellow'),
            'green': sum(1 for a in accounts if a['risk'] == 'green'),
            'pending': sum(a['pending'] for a in accounts),
            'inactive': sum(1 for a in accounts if a['inactive']),
            'total_contacts': tot_c,
            'promised': tot_prom, 'overdue': tot_overdue,
            'overdue_rate': round(tot_overdue / tot_prom, 4) if tot_prom else 0.0,
            'stale_contacts': tot_stale,
            'stale_rate': round(tot_stale / tot_c, 4) if tot_c else 0.0,
            'actions_total': sum(a['actions_total'] for a in accounts),
        }

        accounts.sort(key=lambda a: (a['risk'] != 'red', -a['overdue'], -a['stale_contacts']))

        return jsonify({
            'coverage': coverage, 'windows': windows,
            'team_choices': team_choices, 'teams': teams, 'accounts': accounts, 'summary': summary,
            'date_from': date_from, 'date_to': date_to, 'stale_days': stale_days,
        })


    def _admin_team_rows(db, sms_by_uid, date_filter_r, date_params, price_for):
        return team_summary.units(
            db, sms_by_uid, date_filter_r, date_params, _today_range_sql('created_at', db),
            price_for, _mail_baseline(db), _mail_amounts, _mail_micros, _unassigned_sms_price(db))


    @app.route('/api/admin/export-teams', methods=['GET'])
    @login_required
    def export_teams_stats():
        """Exporta la estadistica por equipos a Excel (solo administrador)."""
        if session.get('role') != 'admin':
            return jsonify({'error': 'No autorizado'}), 403

        db = get_db()
        date_from, date_to = date_range_params()
        if not OPENPYXL_AVAILABLE:
            return internal_error(RuntimeError('openpyxl unavailable'))
        date_filter, params = _date_range_sql('created_at', date_from, date_to)
        date_filter_r, _ = _date_range_sql('r.created_at', date_from, date_to)
        sms = team_summary.period_sms(db, 'created_by IS NOT NULL', [], date_filter, params)
        team_rows = _admin_team_rows(db, sms, date_filter_r, params, _make_sms_price_resolver(db))

        wb = Workbook()
        ws = wb.active
        ws.title = "Equipos"

        headers = [
            "Equipo", "Administrador", "Miembros", "Total SMS",
            "SMS facturados (segmentos)", "Enviados", "Fallidos", "Costo", "Hoy", "Exito %",
            "Costo enviados", "Costo fallidos", "Precio promedio",
            "Correos enviados", "Costo correos", "Precio medio correo"
        ]
        ws.append(headers)
        header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF")
        # Preserve the legacy assigned-only worksheet for existing spreadsheets.
        # The full workbook reconciles to the dashboard including the unassigned pool.
        for row in team_rows:
            admin = row['unit_role'] == 'admin'
            sheet = ws
            if row.get('unassigned'):
                if not row['total'] and not row['today']:
                    continue
                sheet = wb.create_sheet('Sin asignar')
                sheet.append(headers)
            sheet.append([
                'Administrador' if admin else row['team_name'],
                'Cuenta admin' if admin else row['admin_username'],
                row['member_count'], row['total'], row['billed_segments'], row['sent'],
                row['failed'], row['total_cost'], row['today'], f"{row['rate']}%",
                row['sent_cost'], row['failed_cost'], row['unit_price'],
                row['email_sent'], row['email_cost'], row['email_unit_price']
            ])

        widths = [22, 20, 12, 12, 12, 12, 12, 10, 10, 14, 14, 14, 14, 16, 14, 20]
        for sheet in wb:
            for i, w in enumerate(widths, 1):
                sheet.column_dimensions[get_column_letter(i)].width = w
                cell = sheet.cell(row=1, column=i)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center")
            sheet.freeze_panes = "A2"

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        period = ""
        if date_from or date_to:
            period = f"_{date_from or 'inicio'}_{date_to or 'fin'}"
        filename = f"estadisticas_equipos{period}_{(datetime.utcnow() - timedelta(hours=4)).strftime('%Y%m%d')}.xlsx"
        return send_file(
            output,
            as_attachment=True,
            download_name=filename,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )

    @app.route('/api/admin/team-daily-stats', methods=['GET'])
    @login_required
    def get_team_daily_stats():
        """Daily SMS statistics for the selected VE window, defaulting to 30 days."""
        from datetime import datetime, timedelta
        db = get_db()
        user_id, role = g.user['id'], g.user['role']

        if role == 'admin':
            date_filter = ""
            params = ()
        else:
            member_ids = _scope_user_ids(user_id, role)
            if member_ids:
                placeholders = ','.join('?' * len(member_ids))
                date_filter = f" AND created_by IN ({placeholders})"
                params = tuple(member_ids)
            else:
                # inbox admin-all already handled above; safe fallback to own
                date_filter = " AND created_by = ?"
                params = (user_id,)

        # No parameters retains the legacy rolling view. Explicit blanks request all dates.
        date_from, date_to = date_range_params()
        today = (datetime.utcnow() - timedelta(hours=4)).date()
        if 'date_from' not in request.args and 'date_to' not in request.args:
            date_from, date_to = (today - timedelta(days=29)).isoformat(), today.isoformat()
        window, bounds = _date_range_sql('created_at', date_from, date_to)
        _u_day = tz_date_expr('created_at', -4)
        rows = db.execute(f"""
        SELECT
            {_u_day} as day,
            COUNT(*) as total,
            SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) as sent,
            SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) as failed
        FROM sms_attempts
        WHERE 1=1 {window} {date_filter}
        GROUP BY {_u_day}
        ORDER BY day ASC
    """, bounds + list(params)).fetchall()

        # Fill in missing days with zeros
        # PG returns `day` as a date object while SQLite returns a str; the lookup
        # keys below are always 'YYYY-MM-DD' strings, so normalize the dict key via
        # str() to keep both backends identical (PG: date -> 'YYYY-MM-DD'; SQLite:
        # str of str is idempotent).
        stats = {}
        for row in rows:
            stats[str(row['day'])] = {'total': row['total'], 'sent': row['sent'], 'failed': row['failed']}

        _now_ve = today.isoformat()
        days = sorted(stats)
        first = datetime.fromisoformat(date_from or (days[0] if days else date_to or _now_ve)).date()
        last = datetime.fromisoformat(date_to or max(_now_ve, first.isoformat())).date()
        if 0 <= (last-first).days <= 3660:
            days = [(first + timedelta(days=i)).isoformat() for i in range((last-first).days + 1)]
        result = []
        for day in days:
            result.append({
                'day': day,
                'total': stats.get(day, {}).get('total', 0),
                'sent': stats.get(day, {}).get('sent', 0),
                'failed': stats.get(day, {}).get('failed', 0)
            })

        # Compute summary totals
        total_all = sum(r['total'] for r in result)
        sent_all = sum(r['sent'] for r in result)
        today_str = _now_ve
        today_all = stats.get(today_str, {}).get('total', 0)

        return jsonify({'daily_stats': result, 'total': total_all, 'today': today_all, 'sent': sent_all})

    # ==================== Estadisticas por Equipo (Admin) ====================

    @app.route('/api/admin/team-stats', methods=['GET'])
    @login_required
    def get_team_stats():
        """Get aggregated SMS statistics grouped by team (for system admin only)"""
        if session['role'] != 'admin':
            return jsonify({'error': 'Acceso denegado'}), 403

        from datetime import datetime, timedelta
        db = get_db()

        _base_ve = datetime.utcnow() - timedelta(hours=4)
        today = _base_ve.date().isoformat()
        lo, hi = ve_day_utc_bounds((_base_ve.date()-timedelta(days=29)).isoformat(), today)
        team_admins, totals, daily = team_summary.chart(db, lo, hi, tz_date_expr('created_at', -4))
        teams = []
        for ta in team_admins:
            ta_id = ta['id']
            total_row = totals[ta_id]
            daily_stats = {}
            for dr in daily[ta_id]:
                daily_stats[str(dr['day'])] = {'total': dr['total'], 'sent': dr['sent']}

            chart_data = []
            for i in range(29, -1, -1):
                day = (_base_ve - timedelta(days=i)).strftime('%Y-%m-%d')
                chart_data.append({
                    'day': day,
                    'total': daily_stats.get(day, {}).get('total', 0),
                    'sent': daily_stats.get(day, {}).get('sent', 0)
                })

            total_sms = total_row['total'] if total_row and total_row['total'] else 0
            sent_sms = total_row['sent'] if total_row and total_row['sent'] else 0
            success_rate = round(sent_sms / total_sms * 100, 1) if total_sms > 0 else 0

            teams.append({
                'team_admin_id': ta_id,
                'team_name': ta['full_name'] or ta['username'],
                'username': ta['username'],
                'is_active': ta['is_active'],
                'member_count': ta['member_count'],
                'daily_limit': json.loads(ta['settings'] or '{}').get('sms_cap', 0),
                'total_sms': total_sms,
                'sent_sms': sent_sms,
                'failed_sms': total_row['failed'] if total_row and total_row['failed'] else 0,
                'pending_sms': total_row['pending'] if total_row and total_row['pending'] else 0,
                'today_sms': daily_stats.get(today, {}).get('total', 0),
                'success_rate': success_rate,
                'daily_chart': chart_data
            })

        # Grand totals
        grand_total = sum(t['total_sms'] for t in teams)
        grand_sent = sum(t['sent_sms'] for t in teams)
        grand_today = sum(t['today_sms'] for t in teams)
        grand_members = sum(t['member_count'] for t in teams) + sum(t['deleted_at'] is None for t in team_admins)

        return jsonify({
            'teams': teams,
            'summary': {
                'total_teams': len(teams),
                'total_members': grand_members,
                'total_sms': grand_total,
                'today_sms': grand_today,
                'sent_sms': grand_sent,
                'success_rate': round(grand_sent / grand_total * 100, 1) if grand_total > 0 else 0
            }
        })

    @app.route('/api/voice/statistics', methods=['GET'])
    @login_required
    @stats_cache_namespace('voice_stats')
    def voice_statistics():
        db = get_db()
        scope = ''
        params = []
        if g.user['role'] == 'team_member':
            scope = ' AND created_by = ?'
            params = [g.user['id']]
        elif g.user['role'] == 'team_admin':
            scope = " AND created_by IN (SELECT id FROM users WHERE role<>'staff_member' AND (id=? OR team_creator_id=?))"
            params = [g.user['id'], g.user['id']]
        # Venezuela business timezone (UTC-4, no DST): daily buckets use local day.
        _day_expr = tz_date_expr('initiated_at', -4)
        _offset_now = datetime.utcnow() - timedelta(hours=4)
        today = _offset_now.strftime('%Y-%m-%d')
        today_calls = db.execute(
            f"SELECT COUNT(*) AS c FROM voice_records WHERE {_day_expr}=? {scope}", [today] + params
        ).fetchone()['c']
        total = db.execute(f"SELECT COUNT(*) AS c FROM voice_records WHERE 1=1 {scope}", params).fetchone()['c']
        completed = db.execute(
            f"SELECT COUNT(*) AS c FROM voice_records WHERE status='completed' {scope}", params
        ).fetchone()['c']
        failed = db.execute(
            f"SELECT COUNT(*) AS c FROM voice_records WHERE status IN ('failed','no-answer','busy','canceled') {scope}",
            params
        ).fetchone()['c']
        pending = db.execute(
            f"SELECT COUNT(*) AS c FROM voice_records WHERE status IN ('pending','initiated','ringing','answered') {scope}",
            params
        ).fetchone()['c']
        total_duration = db.execute(
            f"SELECT COALESCE(SUM(duration),0) AS s FROM voice_records WHERE status='completed' {scope}", params
        ).fetchone()['s'] or 0
        last7 = []
        for i in range(6, -1, -1):
            day = (_offset_now - timedelta(days=i)).strftime('%Y-%m-%d')
            c = db.execute(
                f"SELECT COUNT(*) AS c FROM voice_records WHERE {_day_expr}=? {scope}", [day] + params
            ).fetchone()['c']
            last7.append({'date': day, 'count': c})
        answer_rate = (completed / total * 100) if total else 0
        caller_country = normalize_country(g.user.get('country')) if hasattr(g, 'user') else ''
        route = business_policy.member(db, g.user) if g.user['role']!='admin' else {}
        caller_country = route.get('voice_country', caller_country)
        vcfg = resolve_voice_config(caller_country)
        provider = (vcfg or {}).get('provider', 'simulation')
        caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
        configured = is_voice_configured(caller_country)
        # Con infin8linx, el agente debe tener extension fija propia para llamar.
        can_call = route.get('voice', True) and configured and bool(caller_ext)
        if can_call and g.user['role'] != 'admin':
            can_call = _voice_binding_valid(db, g.user, caller_country, route)
        return jsonify({
            'today_calls': today_calls, 'total': total, 'completed': completed,
            'failed': failed, 'pending': pending,
            'total_duration': int(total_duration),
            'answer_rate': round(answer_rate, 1),
            'last_7_days': last7,
            'configured': configured,
            'provider': provider,
            'caller_country': caller_country,
            'caller_ext': caller_ext,
            'can_call': can_call,
        })


    @app.route('/api/email/statistics', methods=['GET'])
    @login_required
    @stats_cache_namespace('email_stats')
    def email_statistics_api():
        db = get_db()
        user = g.user
        where, params = _email_scope_where(user)
        date_from, date_to = date_range_params()
        # Venezuela business timezone (UTC-4, no DST): daily buckets use local day.
        _day_expr = tz_date_expr('r.created_at', -4)
        _offset_now = datetime.utcnow() - timedelta(hours=4)
        if date_from:
            where += f" AND {_day_expr} >= ?"; params.append(date_from)
        if date_to:
            where += f" AND {_day_expr} <= ?"; params.append(date_to)
        row = db.execute(
            f"SELECT COUNT(*) AS total, "
            f"SUM(CASE WHEN r.status IN ('sent','simulated') THEN 1 ELSE 0 END) AS sent, "
            f"SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END) AS failed, "
            f"SUM(CASE WHEN r.status='pending' THEN 1 ELSE 0 END) AS pending, "
            f"SUM(CASE WHEN r.status='suppressed' THEN 1 ELSE 0 END) AS suppressed "
            f"FROM email_records r WHERE {where}", params
        ).fetchone()
        total = int(row['total'] or 0)
        sent = int(row['sent'] or 0)
        failed = int(row['failed'] or 0)
        pending = int(row['pending'] or 0)
        suppressed = int(row['suppressed'] or 0)
        # last 7 days in Venezuela timezone (date filter reused for the windowed query)
        cutoff = (_offset_now - timedelta(days=6)).strftime('%Y-%m-%d')
        chart_where = where + f" AND {_day_expr} >= ?"
        chart_params = params + [cutoff]
        chart = db.execute(
            f"SELECT {_day_expr} AS d, COUNT(*) AS n FROM email_records r "
            f"WHERE {chart_where} GROUP BY {_day_expr}", chart_params
        ).fetchall()
        unit_price = get_email_unit_price()
        billed = db.execute(
            f"SELECT {_mail_amounts('r')} FROM email_records r WHERE {where} AND r.status='sent'",
            params
        ).fetchone()
        total_cost = _mail_micros(billed, _mail_baseline(db)) / 1000000
        cfg = get_email_config()
        return jsonify({
            'total': total, 'sent': sent, 'failed': failed,
            'pending': pending, 'suppressed': suppressed,
            'success_rate': round(sent * 100.0 / total, 1) if total else 0.0,
            'configured': is_email_configured(cfg), 'paused': email_paused(cfg),
            'cost': total_cost,
            'unit_price': unit_price,
            'last_7_days': [{'date': r['d'], 'count': int(r['n'] or 0)} for r in chart],
        })

    return SimpleNamespace(
        _sms_hourly_series=_sms_hourly_series,
        _recon_scope_sql=_recon_scope_sql,
        _recon_scope_params=_recon_scope_params,
        _sms_reconciliation_block=_sms_reconciliation_block,
        _settlement_report=_settlement_report,
        _quality_voice_gaps=_quality_voice_gaps,
        _quality_touches=_quality_touches,
        _admin_team_rows=_admin_team_rows,
    )
