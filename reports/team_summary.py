"""Account-level maps shared by the administrator dashboard and workbook."""
from collections import defaultdict
import sms_billing


def period_sms(db, sms_scope, sms_args, date_filter, date_params):
    real = "LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'"
    return {r['uid']: dict(r) for r in db.execute(f"""
        SELECT created_by AS uid, COUNT(id) AS total, MAX(created_at) AS last_activity,
               SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) AS sent,
               SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
               SUM(CASE WHEN status IN ('pending','scheduled') THEN 1 ELSE 0 END) AS pending,
               SUM(CASE WHEN {real} THEN billed_segments ELSE 0 END) AS seg_total,
               SUM(CASE WHEN status IN ('sent','delivered') AND {real} THEN billed_segments ELSE 0 END) AS seg_sent,
               SUM(CASE WHEN status='failed' AND {real} THEN billed_segments ELSE 0 END) AS seg_failed, {sms_billing.aggregates()}
        FROM sms_billed_attempts WHERE {sms_scope} {date_filter} GROUP BY created_by
    """, sms_args + date_params).fetchall()}


def units(db, sms_by_uid, date_filter_r, date_params, today_condition, price_for,
          baseline, mail_amounts, mail_micros, unassigned_price):
    """Only for system administrators. Archived accounts retain their usage."""
    all_teams_list = []
    archived = set()
    owners = []
    members = defaultdict(list)
    for user in db.execute("""
            SELECT id, username, full_name, role, team_creator_id, deleted_at
            FROM users WHERE role NOT IN ('hr_recruiter','trainer','staff_member') ORDER BY id""").fetchall():
        uid = user['id']
        if user['deleted_at'] is not None:
            archived.add(uid)
        if user['role'] in ('team_admin','admin'):
            owners.append(user)
        if user['team_creator_id'] and user['team_creator_id'] != uid:
            members[user['team_creator_id']].append(uid)

    # (2) Today's sends per account (single grouped, sargable scan).
    _today_cond = today_condition
    today_by_uid = {}
    for r in db.execute(f"""
            SELECT created_by AS uid, COUNT(*) AS c FROM sms_attempts
            WHERE created_by IS NOT NULL AND {_today_cond} GROUP BY created_by
        """).fetchall():
        today_by_uid[r['uid']] = int(r['c'] or 0)
    # (3) Really-sent emails per account in the window (facturacion global).
    _email_filter = date_filter_r.replace('r.created_at', 'er.created_at')
    email_by_uid = {}
    for r in db.execute(f"""
            SELECT created_by AS uid, COUNT(*) AS c, {mail_amounts('er')} FROM email_records er
            WHERE status='sent' AND created_by IS NOT NULL {_email_filter}
            GROUP BY created_by
        """, list(date_params)).fetchall():
        email_by_uid[r['uid']] = (int(r['c']), mail_micros(r, baseline))

    def _build_unit_row(name, label, user_ids, unit_role='team_admin'):
        """Build one summary/detail row for a set of user ids, aggregating
        purely from the grouped maps above (zero extra SQL per unit)."""
        _zero = {'total': 0, 'sent': 0, 'failed': 0, 'seg_total': 0, 'seg_sent': 0, 'seg_failed': 0}
        t_total = t_sent = t_failed = 0
        _seg_total = _seg_sent = _seg_failed = 0
        t_today = t_email_sent = t_email_micros = 0
        t_cost = s_cost = f_cost = raw_cost = 0.0
        for uid in (user_ids or []):
            a = sms_by_uid.get(uid, _zero)
            p = price_for(uid)
            t_total += a['total']
            t_sent += a['sent']
            t_failed += a['failed']
            _seg_total += a['seg_total']
            _seg_sent += a['seg_sent']
            _seg_failed += a['seg_failed']
            t_today += today_by_uid.get(uid, 0)
            n, micros = email_by_uid.get(uid, (0, 0))
            t_email_sent += n
            t_email_micros += micros
            amounts = sms_billing.amounts(a, p)
            raw_cost += amounts['total']
            t_cost += round(amounts['total'], 2)
            s_cost += amounts['sent']
            f_cost += amounts['failed']
        t_cost, s_cost, f_cost = round(t_cost, 2), round(s_cost, 2), round(f_cost, 2)
        t_rate = round((t_sent / t_total * 100), 1) if t_total > 0 else 0
        # Precio unitario medio ponderado del equipo (costo / segmentos). Solo
        # tiene sentido cuando hay segmentos facturados; la columna COSTO es
        # igual a 'precio x SMS Fact.' cuando todas las cuentas comparten pais.
        t_unit_price = sms_billing.unit(raw_cost, _seg_total, 0)
        t_email_cost = t_email_micros / 1000000

        return {
            'unit_role': unit_role,
            'team_name': name,
            'admin_name': name,
            'admin_username': label,
            'team_admin_username': label,
            'team_admin': label,
            'member_count': len(set(user_ids or []) - archived),
            'total': t_total,
            'sent': t_sent,
            'failed': t_failed,
            'billed_segments': _seg_total,
            'sent_segments': _seg_sent,
            'failed_segments': _seg_failed,
            'today': t_today,
            'rate': t_rate,
            'unit_price': t_unit_price,
            'total_cost': t_cost,
            'sent_cost': s_cost,
            'failed_cost': f_cost,
            'cost_total': t_cost,
            'cost_sent': s_cost,
            'cost_failed': f_cost,
            'email_sent': t_email_sent,
            'email_cost': t_email_cost,
            'email_unit_price': round(t_email_cost / t_email_sent, 6) if t_email_sent else 0,
        }


    for owner in sorted(owners, key=lambda u: u['role'] == 'admin'):
        uid = owner['id']
        admin = owner['role'] == 'admin'
        label = owner['username']
        ids = [uid] if admin else sorted([uid, *members[uid]])
        all_teams_list.append(_build_unit_row(
            owner['full_name'] or ('Administrador' if admin else label),
            label, ids, owner['role']))

    # (c) Unassigned SMS (created_by IS NULL), including legacy imports.
    # Archiving a user preserves created_by. These rows were invisible in
    # the panel, which is exactly the gap vs the operator report. Show them
    # as their own "Sin asignar" row (report-only, NO data change) and fold
    # them into the grand totals so the summary cards match the provider.
    ua_params = list(date_params)
    ua_row = db.execute(f"""
        SELECT
            COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN 1 ELSE 0 END), 0) AS sent,
            COALESCE(SUM(CASE WHEN r.status='failed' THEN 1 ELSE 0 END), 0) AS failed,
            COALESCE(COUNT(r.id), 0) AS total,
            COALESCE(SUM(r.billed_segments), 0) AS segments,
            COALESCE(SUM(CASE WHEN r.status IN ('sent','delivered') THEN r.billed_segments ELSE 0 END), 0) AS seg_sent,
            COALESCE(SUM(CASE WHEN r.status='failed' THEN r.billed_segments ELSE 0 END), 0) AS seg_failed, {sms_billing.aggregates()}
        FROM sms_billed_attempts r
        WHERE r.created_by IS NULL
          AND COALESCE(r.api_msg,'') NOT LIKE '%simulado%'
          {date_filter_r}
    """, ua_params).fetchone()
    ua_total = int(ua_row['total'] or 0)
    ua_sent = int(ua_row['sent'] or 0)
    ua_failed = int(ua_row['failed'] or 0)
    ua_seg_total = int(ua_row['segments'] or 0)
    ua_seg_sent = int(ua_row['seg_sent'] or 0)
    ua_seg_failed = int(ua_row['seg_failed'] or 0)
    ua_today_row = db.execute(f"""
        SELECT COUNT(*) AS c FROM sms_attempts
        WHERE created_by IS NULL AND {today_condition}
          AND LOWER(COALESCE(api_msg,'')) NOT LIKE '%simulado%'
    """).fetchone()
    ua_today = int(ua_today_row['c'] or 0) if ua_today_row else 0
    ua_rate = round((ua_sent / ua_total * 100), 1) if ua_total else 0
    ua_price = unassigned_price
    ua_amount = sms_billing.amounts(ua_row, ua_price)
    ua_cost = round(ua_amount['total'], 2)
    ua_price = sms_billing.unit(ua_amount['total'], ua_seg_total, ua_price)
    unassigned_row = {
        'unit_role': 'unassigned',
        'team_name': 'Sin asignar',
        'admin_name': 'Sin asignar',
        'admin_username': '',
        'team_admin_username': '',
        'team_admin': 'Sin asignar',
        'member_count': 0,
        'total': ua_total,
        'sent': ua_sent,
        'failed': ua_failed,
        'billed_segments': ua_seg_total,
        'sent_segments': ua_seg_sent,
        'failed_segments': ua_seg_failed,
        'today': ua_today,
        'rate': ua_rate,
        'unit_price': round(ua_price, 4),
        'total_cost': ua_cost,
        'sent_cost': round(ua_amount['sent'], 2),
        'failed_cost': round(ua_amount['failed'], 2),
        'cost_total': ua_cost,
        'cost_sent': round(ua_amount['sent'], 2),
        'cost_failed': round(ua_amount['failed'], 2),
        'email_sent': 0,
        'email_cost': 0.0,
        'email_unit_price': 0.0,
        'unassigned': True,
    }
    all_teams_list.append(unassigned_row)

    # Sort the combined list by total SMS desc so the biggest team is on
    # top; the unassigned row always stays at the bottom (key -1).
    all_teams_list.sort(key=lambda x: (-1 if x.get('unit_role') == 'unassigned' else x['total']), reverse=True)

    return all_teams_list


def chart(db, lo, hi, day_expr):
    # Unlike billing, chart counts include simulations and only 'pending' is pending.
    teams = db.execute('''
        SELECT u.id, u.username, u.full_name, u.is_active, u.deleted_at, b.settings,
               COALESCE(m.member_count,0) AS member_count
        FROM users u LEFT JOIN business_access b ON b.uid=u.id
        LEFT JOIN (SELECT team_creator_id, COUNT(*) AS member_count FROM users
                   WHERE deleted_at IS NULL AND role NOT IN ('hr_recruiter','trainer','staff_member') GROUP BY team_creator_id) m ON m.team_creator_id=u.id
        WHERE u.role='team_admin' ORDER BY u.username''').fetchall()
    membership = '''WITH membership AS (
        SELECT id AS uid, id AS team FROM users WHERE role='team_admin'
        UNION SELECT id, team_creator_id FROM users WHERE team_creator_id IS NOT NULL AND role NOT IN ('hr_recruiter','trainer','staff_member')
    )'''
    totals = defaultdict(dict)
    for row in db.execute(membership + '''
            SELECT team, SUM(total) AS total, SUM(sent) AS sent,
                   SUM(failed) AS failed, SUM(pending) AS pending
            FROM membership JOIN (
                SELECT created_by, COUNT(*) AS total,
                    SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) AS sent,
                    SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending
                FROM sms_attempts GROUP BY created_by
            ) a ON a.created_by=uid GROUP BY team''').fetchall():
        totals[row['team']] = {key:int(row[key]) for key in ('total','sent','failed','pending')}
    daily = defaultdict(list)
    for row in db.execute(membership + f'''
            SELECT team, {day_expr} AS day, COUNT(*) AS total,
                   SUM(CASE WHEN status IN ('sent','delivered') THEN 1 ELSE 0 END) AS sent
            FROM sms_attempts JOIN membership ON created_by=uid
            WHERE created_at >= ? AND created_at < ?
            GROUP BY team, {day_expr}''', (lo, hi)).fetchall():
        daily[row['team']].append(row)
    return teams, totals, daily
