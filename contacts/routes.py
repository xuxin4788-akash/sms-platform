"""Contacts routes registration and domain helpers."""
from types import SimpleNamespace
import csv
import io
import re
import sqlite3
import work_watch
import sms_numbers
from datetime import datetime
from flask import g, jsonify, request, session
from core.http_utils import json_body, pagination_params


def install(app, deps):
    _contact_country = deps._contact_country
    _contact_phone = deps._contact_phone
    _log_error = deps._log_error
    _phone_digits_tail = deps._phone_digits_tail
    _row_with_dates = deps._row_with_dates
    _scope_where = deps._scope_where
    _scope_where_unnamed = deps._scope_where_unnamed
    _sender_scope = deps._sender_scope
    _sender_team_clause = deps._sender_team_clause
    _team_member_ids = deps._team_member_ids
    _team_scope_owner_id = deps._team_scope_owner_id
    get_db = deps.get_db
    has_page_permission = deps.has_page_permission
    internal_error = deps.internal_error
    lock_user_row = deps.lock_user_row
    login_required = deps.login_required

    # ============================================================
    # Contacts API
    # ============================================================

    def _contact_visible_where(alias: str = "c") -> tuple[str, list]:
        """Return (WHERE clause fragment, params) for contacts visible to current user.

        admin          -> all contacts
        team_admin     -> own + team members' contacts
        custom role    -> the team of the team_admin who created this user
        team_member    -> own contacts only
        """
        return _scope_where(alias, g.user['id'], g.user['role'])


    def _group_shared_owner(uid: int, role) -> int | None:
        """Resolve the team-admin id that a group should be shared under, for
        team-shared group visibility.

        - team_admin     -> uid (their whole team shares the group)
        - member/custom  -> their own team_admin (via team_creator_id), so a normal
                            "agent" can see and use groups created by their team
                            admin / teammates; falls back to None (own-only) when
                            the user belongs to no team.
        """
        if role == 'team_admin':
            return uid
        db = get_db()
        row = db.execute("SELECT team_creator_id FROM users WHERE id=?", (uid,)).fetchone()
        return (row['team_creator_id'] if row and row['team_creator_id'] is not None else None)


    def _group_visible_where(alias: str, uid: int, role) -> tuple[str, list]:
        """Return (WHERE fragment, params) for contact_groups visible to the current
        user. Groups are team-shared resources:
          admin          -> all groups
          team_admin     -> own + their members' groups
          member/custom  -> the team of their team_admin (incl. the admin and the
                            partner members); no team -> own only
        """
        if role == 'admin':
            return "1=1", []
        owner = _group_shared_owner(uid, role)
        if owner is not None:
            return (f"({alias}.created_by = ? OR {alias}.created_by IN "
                f"(SELECT id FROM users WHERE team_creator_id = ? AND role<>'staff_member'))", [owner, owner])
        return f"{alias}.created_by = ?", [uid]


    def _group_assignable(uid: int, role, group_id) -> bool:
        """Whether the user may assign a contact to the given group.

        Mirrors the group dropdown visibility (_group_visible_where): any group
        the user can SEE in their dropdown is also a valid assignment target.
        Replaces the older 'own groups only' checks that silently dropped a
        team-shared group chosen by a member (contact got saved with no group,
        so the group looked empty afterwards).
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return False
        db = get_db()
        where, params = _group_visible_where('cg', uid, role)
        row = db.execute(
            "SELECT cg.id FROM contact_groups cg WHERE cg.id=? AND (" + where + ")",
            [gid] + params
        ).fetchone()
        return row is not None


    def _contact_scope_for_group(alias: str, uid: int, role, group_id) -> tuple[str, list]:
        """Contact-visibility WHERE for a selected group.

        Contacts are ALWAYS account-isolated and never shared via a group, no
        matter which (even team-shared) group is selected. A group is only a
        container/filter for the rows the current account is already allowed to
        see; putting a contact into a group must NEVER widen its visibility to the
        rest of the team. So this returns the normal per-role scope:

          admin        -> 1=1 (all)
          team_admin   -> own + their team members (their managed scope)
          member/custom-> own only

        The selected group_id is intentionally ignored for scoping purposes (it is
        still applied as a plain `group_id = ?` filter by the caller).
        """
        return _scope_where(alias, uid, role)


    def _can_manage_contact(contact: sqlite3.Row | None) -> bool:
        """Whether the current user is allowed to edit/delete the given contact."""
        if contact is None:
            return False
        role = session.get('role')
        if role == 'admin':
            return True
        owner = contact['created_by']
        if role == 'team_admin':
            return owner == session['user_id'] or owner in _team_member_ids(session['user_id'])
        # custom role scoped to its team_admin's team
        tmo = _team_scope_owner_id(session.get('user_id'), role)
        if tmo is not None:
            return owner == session['user_id'] or owner == tmo or owner in _team_member_ids(tmo)
        return owner == session['user_id']


    def _parse_money(value):
        """Parse a numeric money field coming from JSON; return float or 0.0."""
        if value is None or value == '':
            return 0.0
        try:
            v = float(str(value).replace(',', '').strip())
            return round(v, 2)
        except (TypeError, ValueError):
            return 0.0


    def _parse_dt(value):
        """Parse a datetime coming from JSON into a 'YYYY-MM-DD HH:MM:SS' string.
        Accepts both ISO ('YYYY-MM-DD[T ]HH:MM[:SS]', from datetime-local) and the
        Spanish habit 'DD/MM/YYYY[ HH:MM[:SS]]'. Empty/None or unparseable -> None
        (used to clear a promised follow-up)."""
        if value is None:
            return None
        s = str(value).strip()
        if not s:
            return None
        if s.endswith('Z'):
            s = s[:-1]
        s = s.replace('T', ' ')
        out = '%Y-%m-%d %H:%M:%S'
        # ISO first, then Spanish habit (DD/MM/AAAA)
        patterns = (
            # ISO date+time
            (r'(\d{4})-(\d{2})-(\d{2})[ ](\d{1,2}):(\d{2}):(\d{2})', '%Y-%m-%d %H:%M:%S'),
            (r'(\d{4})-(\d{2})-(\d{2})[ ](\d{1,2}):(\d{2})', '%Y-%m-%d %H:%M'),
            (r'(\d{4})-(\d{2})-(\d{2})', '%Y-%m-%d'),
            # Spanish habit DD/MM/AAAA
            (r'(\d{1,2})/(\d{1,2})/(\d{4})[ ](\d{1,2}):(\d{2}):(\d{2})', '%d/%m/%Y %H:%M:%S'),
            (r'(\d{1,2})/(\d{1,2})/(\d{4})[ ](\d{1,2}):(\d{2})', '%d/%m/%Y %H:%M'),
            (r'(\d{1,2})/(\d{1,2})/(\d{4})', '%d/%m/%Y'),
            # Spanish with 4-digit year then time, and dots as separators
            (r'(\d{1,2})\.(\d{1,2})\.(\d{4})[ ](\d{1,2}):(\d{2})', '%d.%m.%Y %H:%M'),
            (r'(\d{1,2})\.(\d{1,2})\.(\d{4})', '%d.%m.%Y'),
        )
        for pat, fmt in patterns:
            m = re.match(pat, s)
            if m:
                try:
                    dt = datetime.strptime(m.group(0), fmt)
                    # Si solo se indico la fecha, se asume el fin del dia: la promesa
                    # es valida durante todo el dia (cualquier contacto ese dia cuenta
                    # como cumplido). Evita marcar como vencida al scotar solo fecha.
                    if not re.search(r':\d{2}(:\d{2})?', m.group(0)):
                        dt = dt.replace(hour=23, minute=59, second=59)
                    return dt.strftime(out)
                except ValueError:
                    return None
        return None



    def _contact_stats_map(contacts):
        """Aggregate per-phone SMS count, call count and total talk seconds for the
        given contacts, matching by the last 10 digits (tolerant to +/prefix
        differences). Scoped like SMS/voice records: admin = all, team_admin = own
        + team members, team_member = own.
        Returns {phone_key: {'sms': n, 'calls': n, 'talk_time': seconds}}.
        """
        out = {}
        if not contacts:
            return out
        uid = session.get('user_id')
        role = session.get('role')

        # Build set of candidate phone keys (both full digits and last 10).
        keys = set()
        for c in contacts:
            k = _phone_digits_tail(c['phone'])
            if k:
                keys.add(k)
        if not keys:
            return out
        keylist = sorted(keys)

        # Build a lowercase-email -> set(phone keys) map for email-count matching.
        email_map = {}
        for c in contacts:
            k = _phone_digits_tail(c['phone'])
            eml = (c.get('email') or '').strip().lower()
            if k and eml:
                email_map.setdefault(eml, set()).add(k)

        # Scope clause on records (mirrors sms/voice visibility).
        scope, sparams = _scope_where_unnamed(uid, role)
        if role != 'admin':
            scope = ' AND (' + scope + ')'
        sparams = list(sparams)

        # Coarse SQL pre-filter: match the last 8 digits with a LIKE wildcard, then
        # exact last-10 matching is done in Python (avoids a full table scan).
        tails8 = sorted({re.sub(r'\D', '', str(c['phone']))[-8:]
                         for c in contacts if re.sub(r'\D', '', str(c['phone'] or ''))})
        if not tails8:
            return out
        like_clause = ' OR '.join(['phone LIKE ?'] * len(tails8))
        like_params = [f'%{t}' for t in tails8]

        # SMS counts.
        try:
            rows = get_db().execute(
                "SELECT phone FROM sms_records WHERE (" + like_clause + ")" + scope,
                like_params + sparams).fetchall()
            for r in rows:
                k = _phone_digits_tail(r['phone'])
                if k in keys:
                    out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})['sms'] += 1
        except Exception:
            pass

        # Voice counts + duration (talk time only counts answered/completed calls).
        try:
            rows = get_db().execute(
                "SELECT phone, duration, status FROM voice_records WHERE (" + like_clause + ")" + scope,
                like_params + sparams).fetchall()
            for r in rows:
                k = _phone_digits_tail(r['phone'])
                if k in keys:
                    d = out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})
                    d['calls'] += 1
                    if str(r['status'] or '').lower() in ('completed', 'answered', 'conectada'):
                        try:
                            d['talk_time'] += int(r['duration'] or 0)
                        except (TypeError, ValueError):
                            pass
        except Exception:
            pass

        # Email counts (matched by the contact's email against recipient_email).
        if email_map:
            eml_keylist = sorted({k for k in email_map if k})
            if eml_keylist:
                try:
                    eml_ph = ','.join(['?'] * len(eml_keylist))
                    rows = get_db().execute(
                        "SELECT LOWER(recipient_email) AS em FROM email_records "
                        "WHERE LOWER(recipient_email) IN (" + eml_ph + ")" + scope,
                        eml_keylist + sparams).fetchall()
                    for r in rows:
                        for k in email_map.get(r['em'], ()):
                            out.setdefault(k, {'sms': 0, 'calls': 0, 'talk_time': 0, 'emails': 0})['emails'] += 1
                except Exception:
                    pass

        # Re-key result for convenience callers (they look up by contact phone).
        return out


    def _call_result_label(status: str) -> str:
        """Normalize a raw call status/outcome into a short Spanish result label."""
        s = str(status or '').strip().lower()
        return {
            'completed': 'Contestada',
            'answered': 'Contestada',
            'connected': 'Contestada',
            'conectada': 'Contestada',
            'busy': 'Ocupado',
            'no-answer': 'Sin respuesta',
            'failed': 'Fallida',
            'rejected': 'Rechazada',
            'canceled': 'Cancelada',
            'cancelled': 'Cancelada',
            'ringing': 'Timbrando',
            'initiated': 'Iniciada',
            'pending': 'Pendiente',
            'unknown': 'Desconocido',
        }.get(s, 'Desconocido')


    def _call_ts(row, *cols) -> str:
        """Return a normalized 'YYYY-MM-DD HH:MM:SS' string for the first non-empty
        timestamp column present on the row (works for PG datetime and SQLite str)."""
        for col in cols:
            try:
                v = row[col]
            except (IndexError, KeyError):
                v = None
            if v in (None, ''):
                continue
            if isinstance(v, datetime):
                return v.strftime('%Y-%m-%d %H:%M:%S')
            sval = str(v)
            return sval.split('.', 1)[0] if len(sval) >= 19 else sval
        return ''


    def _last_call_map(contacts) -> dict:
        """For each contact (matched by last-10 phone digits), return the single most
        recent Infinity voice call.
        Same role scope as SMS/voice records.
        Returns {phone_key: {result, status, at, duration, channel}}.
        """
        out: dict = {}
        if not contacts:
            return out
        uid, role = g.user['id'], g.user['role']
        keys = {k for c in contacts
                for k in (_phone_digits_tail(c['phone']),) if k}
        if not keys:
            return out
        if role == 'team_admin':
            # Latest call follows the contact scope, excluding onboarding roles.
            sparams = [uid] + _team_member_ids(uid)
            scope = "created_by IN (" + ",".join("?" for _ in sparams) + ")"
        else:
            scope, sparams = _scope_where_unnamed(uid, role)
        scope = ' AND (' + scope + ')'
        sparams = list(sparams)

        # Keep the all-time lookup separate from the 180-day counts.
        suffix = 'RIGHT(phone,8)' if get_db().db_type == 'postgres' else 'substr(phone,-8)'
        tails = sorted({k[-8:] for k in keys})
        placeholders = ','.join('?' for _ in tails)

        def _consider(rows, channel):
            for r in rows:
                k = _phone_digits_tail(r['phone'])
                if k not in keys:
                    continue
                at = _call_ts(r, 'finished_at', 'answer_at', 'initiated_at', 'created_at')
                cur = out.get(k)
                if cur is not None and cur.get('at') and (not at or cur['at'] >= at):
                    continue
                try:
                    dur = int(r['duration'] or 0)
                except (TypeError, ValueError):
                    dur = 0
                raw = r['status']
                out[k] = {
                    'result': _call_result_label(raw),
                    'status': str(raw or ''),
                    'at': at,
                    'duration': dur,
                    'channel': channel,
                }

        # 电呼 (Infinity/simulation)
        try:
            rows = get_db().execute(
                "SELECT phone, status, duration, answer_at, initiated_at, finished_at, created_at "
                f"FROM voice_records WHERE {suffix} IN ({placeholders})" + scope,
                tails + sparams).fetchall()
            _consider(rows, 'voice')
        except Exception as exc:
            get_db().rollback()
            _log_error(exc)
        return out


    @app.route('/api/contacts', methods=['GET'])
    @login_required
    def list_contacts():
        db = get_db()
        page, per_page, offset = pagination_params()
        search = request.args.get('search', '').strip()
        group_id = request.args.get('group_id', '', type=str)
        # Activity filters (on aggregated SMS / call counts).
        if group_id and (not re.fullmatch(r'[1-9][0-9]{0,9}', group_id) or int(group_id)>2147483647):
            return jsonify(error='Grupo inválido'), 400
        for key in ('sms_min', 'sms_max', 'calls_min', 'calls_max'):
            if request.args.get(key) and not re.fullmatch(r'[0-9]{1,10}', request.args[key]):
                return jsonify(error='Filtro inválido'), 400
        # Pickers need only the recipient fields. Avoid scanning six months of
        # history for each page and avoid silently dropping recipients after #500.
        if request.args.get('picker') in ('sms', 'email'):
            if set(request.args) - {'picker', 'group_id'}:
                return jsonify(error='Filtro inválido'), 400
            where, params = _contact_scope_for_group('c', g.user['id'], g.user['role'], group_id)
            if group_id:
                where += ' AND c.group_id=?'
                params.append(int(group_id))
            if request.args['picker'] == 'email':
                where += " AND TRIM(COALESCE(c.email,''))<>''"
            rows = db.execute("SELECT c.id,c.name,c.phone,c.email FROM contacts c WHERE " +
                              where + " ORDER BY c.created_at DESC,c.id DESC", params).fetchall()
            return jsonify(contacts=[dict(row) for row in rows], total=len(rows))
        sms_min = request.args.get('sms_min', default=None, type=int)
        sms_max = request.args.get('sms_max', default=None, type=int)
        calls_min = request.args.get('calls_min', default=None, type=int)
        calls_max = request.args.get('calls_max', default=None, type=int)
        sort = request.args.get('sort', 'calls_asc')  # calls_asc default

        # Cross-DB "last 10 digits" phone key (contacts) / record phone key.
        if get_db().db_type == 'postgres':
            c_key = "RIGHT(REGEXP_REPLACE(COALESCE(c.phone,''), '[^0-9]', '', 'g'), 10)"
            sms_key = "RIGHT(REGEXP_REPLACE(COALESCE(sr.phone,''), '[^0-9]', '', 'g'), 10)"
            voc_key = "RIGHT(REGEXP_REPLACE(COALESCE(vr.phone,''), '[^0-9]', '', 'g'), 10)"
        else:
            c_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"
            sms_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(sr.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"
            voc_key = "substr(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(vr.phone,''),'+',''),' ',''),'-',''),'(',''),')',''),'.',''),'#',''),'*',''),'/',''),',',''), -10)"

        uid, role = g.user['id'], g.user['role']
        rec_params = []
        if role == 'team_admin':
            # Historical aggregates include ALL direct reports, even archived
            # and onboarding accounts. _team_member_ids would narrow this set.
            rec_params = [uid] + [row['id'] for row in db.execute(
                "SELECT id FROM users WHERE team_creator_id = ? AND role<>'staff_member'", (uid,)).fetchall()]
        elif role != 'admin':
            rec_params = [uid]

        def record_condition(alias, window):
            if not rec_params:
                return window
            predicate = "= ?" if len(rec_params) == 1 else "IN (" + ",".join("?" for _ in rec_params) + ")"
            return f"{alias}.created_by {predicate} AND ({window})"

        if get_db().db_type == 'postgres':
            _win_sms = "sr.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
            _win_voc = "vr.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
            _win_eml = "er.created_at >= CURRENT_TIMESTAMP - INTERVAL '180 days'"
        else:
            _win_sms = "sr.created_at >= datetime('now','-180 days')"
            _win_voc = "vr.created_at >= datetime('now','-180 days')"
            _win_eml = "er.created_at >= datetime('now','-180 days')"
        # Bounded aggregation: the 180-day window keeps the GROUP BY on the
        # large history tables indexed/bounded instead of a full-table scan.
        _sms_cond = record_condition('sr', _win_sms)
        _voc_cond = record_condition('vr', _win_voc)
        _eml_cond = record_condition('er', _win_eml)

        where, params = _contact_scope_for_group(
            "c", g.user['id'], g.user['role'], group_id)
        params = list(params)
        if 'contact_id' in request.args:
            cid = request.args.get('contact_id', type=int)
            if not cid or not 0 < cid <= 2147483647:
                return jsonify(error='Contacto inválido'), 400
            where += " AND c.id=?"
            params.append(cid)
        if search:
            condition = " AND (c.name LIKE ? OR c.phone LIKE ? OR c.notes LIKE ? OR c.email LIKE ?)"
            where += condition
            params.extend([f'%{search}%'] * 4)
        if group_id:
            where += " AND c.group_id = ?"
            params.append(int(group_id))
        remark = request.args.get('remark', '').strip()
        if remark:
            where += " AND c.remark = ?"
            params.append(remark)
        # Activity range filters (reference the aggregated join aliases).
        activity_filters = []
        for val, alias, ismax in [(sms_min, 'sms_s', False), (sms_max, 'sms_s', True),
                                  (calls_min, 'voc_s', False), (calls_max, 'voc_s', True)]:
            if val is not None:
                op = '<=' if ismax else '>='
                cond = f"COALESCE({alias}.n,0) {op} ?"
                activity_filters.append((cond, int(val)))
        # A pure contact count needs no history. With activity filters, count
        # and page share a single filtered result, including out-of-range pages.
        if not activity_filters:
            total = db.execute("SELECT COUNT(*) AS total FROM contacts c WHERE " + where,
                               params).fetchone()['total']
            if offset >= total:
                return jsonify(contacts=[], total=total, page=page, per_page=per_page,
                               total_pages=(total + per_page - 1) // per_page)

        orders = {
            'calls_asc': 'call_count ASC, sms_count ASC, ',
            'calls_desc': 'call_count DESC, sms_count DESC, ',
            'sms_asc': 'sms_count ASC, call_count ASC, ',
            'sms_desc': 'sms_count DESC, call_count DESC, ',
            'newest': '',
        }
        order = orders.get(sort, orders['calls_asc']) + 'created_at DESC, id DESC'
        early = sort == 'newest' and not activity_filters
        limit = ' ORDER BY c.created_at DESC, c.id DESC LIMIT ? OFFSET ?' if early else ''
        if early:
            params.extend([per_page, offset])

        # Restrict both aggregates before grouping. Avoid regex on the
        # common numeric path, preserving formatted and short numbers.
        if db.db_type == 'postgres':
            def tail(alias, normalized):
                return (f"CASE WHEN translate(right({alias}.phone,10),'0123456789','')='' "
                        f"THEN right({alias}.phone,10) ELSE {normalized} END")
            sms_key = tail('sr', sms_key)
            voc_key = tail('vr', voc_key)
        filters = ''.join(' AND ' + cond for cond, _ in activity_filters)
        params.extend(rec_params * 2)
        params.extend(val for _, val in activity_filters)
        page_limit = '' if early else ' LIMIT ? OFFSET ?'
        if not early:
            params.extend([per_page, offset])
        params.extend(rec_params)
        totals = ('SELECT COUNT(*) AS n FROM ranked' if activity_filters
                  else 'SELECT 0 AS n')
        query = f"""
            WITH visible AS (
                SELECT c.id, c.created_at, {c_key} AS k
                FROM contacts c WHERE {where}{limit}
            ), phones AS (SELECT DISTINCT k FROM visible),
            sms AS (
                SELECT p.k, COUNT(*) AS n FROM sms_records sr
                JOIN phones p ON p.k={sms_key}
                WHERE {_sms_cond} GROUP BY p.k
            ), calls AS (
                SELECT p.k, COUNT(*) AS n,
                       SUM(CASE WHEN vr.status='completed' THEN vr.duration ELSE 0 END) AS t
                FROM voice_records vr JOIN phones p ON p.k={voc_key}
                WHERE {_voc_cond} GROUP BY p.k
            ), metrics AS (
                SELECT p.k, COALESCE(sms_s.n,0) AS sms_count,
                       COALESCE(voc_s.n,0) AS call_count, COALESCE(voc_s.t,0) AS talk_time
                FROM phones p LEFT JOIN sms sms_s ON sms_s.k=p.k
                LEFT JOIN calls voc_s ON voc_s.k=p.k WHERE 1=1 {filters}
            ), ranked AS (
                SELECT v.id, v.created_at, m.sms_count, m.call_count, m.talk_time
                FROM visible v JOIN metrics m ON m.k=v.k
            ), selected AS (
                SELECT * FROM ranked ORDER BY {order}{page_limit}
            ), page_keys AS (
                SELECT s.*, LOWER(TRIM(COALESCE(c.email,''))) AS ek
                FROM selected s JOIN contacts c ON c.id=s.id
            ), mail AS (
                SELECT LOWER(TRIM(er.recipient_email)) AS ek, COUNT(*) AS n
                FROM email_records er WHERE {_eml_cond}
                  AND LOWER(TRIM(er.recipient_email)) IN (SELECT ek FROM page_keys)
                GROUP BY 1
            )
            SELECT c.*, cg.name AS group_name,
                   COALESCE(NULLIF(TRIM(u.full_name), ''), u.username) AS owner_name,
                   p.sms_count, p.call_count, p.talk_time, COALESCE(mail.n,0) AS email_count,
                   totals.n AS _filtered_total
            FROM ({totals}) totals LEFT JOIN page_keys p ON 1=1
            LEFT JOIN contacts c ON c.id=p.id
            LEFT JOIN contact_groups cg ON c.group_id=cg.id
            LEFT JOIN users u ON c.created_by=u.id
            LEFT JOIN mail ON mail.ek=p.ek
            ORDER BY {', '.join('p.' + part for part in order.split(', '))}
        """
        rows = db.execute(query, params).fetchall()
        if activity_filters:
            total = rows[0]['_filtered_total']
        contacts = [row for row in rows if row['id'] is not None]
        last_call = _last_call_map(contacts)

        contact_list = []
        for c in contacts:
            d = dict(c)
            d.pop('_filtered_total')
            d['last_call'] = last_call.get(_phone_digits_tail(d.get('phone')))
            try:
                d['sms_count'] = int(d.get('sms_count') or 0)
                d['call_count'] = int(d.get('call_count') or 0)
                d['talk_time'] = int(d.get('talk_time') or 0)
                d['email_count'] = int(d.get('email_count') or 0)
            except (TypeError, ValueError):
                d['sms_count'] = d['call_count'] = d['talk_time'] = d['email_count'] = 0
            v = d.get('next_follow_up_at')
            if isinstance(v, datetime):
                d['next_follow_up_at'] = v.strftime('%Y-%m-%d %H:%M:%S')
            elif isinstance(v, str) and '.' in v and len(v.split('.', 1)[0]) == 19:
                d['next_follow_up_at'] = v.split('.', 1)[0]
            contact_list.append(d)

        return jsonify({
            'contacts': contact_list,
            'total': total,
            'page': page,
            'per_page': per_page,
            'total_pages': (total + per_page - 1) // per_page
        })

    def _contact_apps(db):
        """Use the same team and public names for selection, templates and writes."""
        own_team_id = _sender_scope(g.user)[0]
        clause, params = _sender_team_clause(own_team_id)
        # ORDER BY must use the GROUP BY expression (the alias k): ordering by the
        # bare aggregated column app_name raises a strict-PostgreSQL error ("column
        # must appear in GROUP BY or be used in an aggregate"), which made /api/apps
        # 500 on PG and silently left the contact editor with only "Sin APP".
        rows = db.execute(
            "SELECT LOWER(TRIM(app_name)) AS k, MAX(app_name) AS app_name FROM email_app_senders "
            "WHERE app_name <> '' AND " + clause + " GROUP BY LOWER(TRIM(app_name)) ORDER BY k",
            params
        ).fetchall()
        names = (row['app_name'].strip() for row in rows)
        return {name.lower(): name for name in names if name}


    def _contact_app_name(raw, allowed):
        if raw is None:
            return ''
        if not isinstance(raw, str):
            return None
        name = raw.strip()
        if not name:
            return ''
        return allowed.get(name.lower()) if len(name) <= 255 else None


    @app.route('/api/contacts', methods=['POST'])
    @login_required
    def create_contact():
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        phone = _contact_phone((data.get('phone') or '').strip(), _contact_country(g.user))
        notes = (data.get('notes') or '').strip()
        remark = (data.get('remark') or '').strip()
        app_name = _contact_app_name(data.get('app_name'), _contact_apps(get_db()))
        if app_name is None:
            return jsonify(error='APP no disponible para esta cuenta'), 403
        amount = _parse_money(data.get('amount'))
        discount_amount = _parse_money(data.get('discount_amount'))
        payment_link = (data.get('payment_link') or '').strip()
        email = (data.get('email') or '').strip()[:255]
        follow_up_note = (data.get('follow_up_note') or '').strip()[:500]
        next_follow_up_at = _parse_dt(data.get('next_follow_up_at'))
        group_id = data.get('group_id', None)
        if not name or not phone:
            return jsonify({'error': 'Nombre y telefono son requeridos'}), 400
        db = get_db()
        user_id = session.get('user_id')
        user_role = session.get('role')
        try:
            if group_id:
                # Any group visible in the user's dropdown (team-shared rule) is a
                # valid target; reject loudly instead of silently dropping it.
                if not _group_assignable(user_id, user_role, group_id):
                    return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
                group_id = int(group_id)
            db.execute(
                "INSERT INTO contacts (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email, next_follow_up_at, follow_up_note, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email,
                 next_follow_up_at, follow_up_note, session.get('user_id'))
            )
            work_watch.touch(db, 'contact')
            db.commit()
            return jsonify({'message': 'Contacto creado', 'phone': phone}), 201
        except Exception as e:
            db.rollback()
            return internal_error(e)


    def _quick_money(value):
        """Accept unambiguous decimal amounts. Reject ambiguous grouping rather than guessing."""
        raw = re.sub(r'^(?:MXN|PEN|COP|ARS|USD|S/|\$)\s*', '', value, flags=re.I)
        if re.fullmatch(r'[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}', raw):
            raw = raw.replace(',', '')
        elif re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}', raw):
            raw = raw.replace('.', '')
        if not re.fullmatch(r'[0-9]{1,12}(?:[.,][0-9]{1,2})?', raw):
            raise ValueError('money')
        return raw.replace(',', '.')


    def _quick_phone(raw, country):
        # Explicit international numbers never inherit the employee's domestic prefix.
        digits = re.sub(r'[ ()\t\-\u00a0]', '', raw)
        if digits.startswith(('+', '00')):
            digits = digits[1:] if digits.startswith('+') else digits[2:]
            country = next((cc for cc, prefix in sms_numbers.CODES.items() if digits.startswith(prefix)), '')
        return sms_numbers.address(raw, country, mobile=False)


    @app.route('/api/contacts/quick', methods=['POST'])
    @login_required
    def quick_contacts():
        """Preview by default. Confirm only a fully valid batch for the signed-in owner."""
        data = request.get_json(silent=True)
        rows = data.get('rows') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
            return jsonify(error='1–200 filas / 每次 1–200 行'), 400
        fields = {'name':255, 'phone':64, 'app_name':255, 'amount':40, 'discount_amount':40,
                  'email':255, 'payment_link':2048, 'notes':2000}
        db, uid = get_db(), g.user['id']
        save = data.get('confirm') is True
        if save:
            lock_user_row(db, uid)
        group = data.get('group_id')
        if group is not None and (type(group) is not int or not 0 < group <= 2147483647
                                  or not _group_assignable(uid, g.user['role'], group)):
            return jsonify(error='Grupo no disponible / 群组不可用'), 403
        apps, country = _contact_apps(db), _contact_country(g.user)
        # Never disclose another employee's existing contacts through duplicate hints.
        existing = set()
        for r in db.execute('SELECT phone, app_name FROM contacts WHERE created_by=?', (uid,)).fetchall():
            try:
                key = _quick_phone(r['phone'].strip(), country)
            except ValueError:
                continue
            existing.add((key, (r['app_name'] or '').strip().lower()))
        result, seen = [], set()
        for row in rows:
            if not isinstance(row, dict) or row.keys() - fields.keys() or any(
                    not isinstance(v, str) or '\x00' in v for v in row.values()):
                return jsonify(error='Formato inválido / 数据格式错误'), 400
            item = {k:row.get(k,'').strip() for k in fields}
            errors = [k for k,n in fields.items() if len(item[k]) > n]
            if not item['name']:
                errors.append('name')
            app_name = _contact_app_name(item['app_name'], apps)
            if app_name is None:
                errors.append('app_name')
            else:
                item['app_name'] = app_name
            try:
                item['phone'] = _quick_phone(item['phone'], country)
            except ValueError:
                errors.append('phone')
            for k in ('amount','discount_amount'):
                if item[k]:
                    try:
                        item[k] = _quick_money(item[k])
                    except ValueError:
                        errors.append(k)
            if item['email'] and not re.fullmatch(r'[^@\s<>"]+@[^@\s<>"]+\.[^@\s<>"]+', item['email']):
                errors.append('email')
            if item['payment_link'] and not re.fullmatch(r"""https?://[\w.-]+(?::\d+)?(?:[/?#][^\s"'<>\\]*)?""", item['payment_link'], re.I):
                errors.append('payment_link')
            if not errors:
                pair = (item['phone'], item['app_name'].lower())
                if pair in existing:
                    errors.append('existing')
                elif pair in seen:
                    errors.append('duplicate')
                seen.add(pair)
            result.append(dict(row=item, errors=sorted(set(errors))))
        if not save or any(r['errors'] for r in result):
            if save:
                db.rollback()
            return jsonify(rows=result, created=0)
        for entry in result:
            r = entry['row']
            db.execute("""INSERT INTO contacts
            (name,phone,app_name,amount,discount_amount,email,payment_link,notes,group_id,created_by)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (r['name'],r['phone'],r['app_name'],r['amount'] or '0',r['discount_amount'] or '0',
                 r['email'],r['payment_link'],r['notes'],group,uid))
        if result:
            work_watch.touch(db, 'contact')
        db.commit()
        return jsonify(created=len(result)), 201


    @app.route('/api/contacts/import-device', methods=['POST'])
    @login_required
    def import_device_contacts():
        """Bulk import contacts selected from the device address book."""
        payload = json_body()
        contacts = payload.get('contacts')
        group_id = payload.get('group_id')

        if not isinstance(contacts, list) or not contacts:
            return jsonify({'error': 'No se recibieron contactos validos'}), 400
        if len(contacts) > 2000:
            return jsonify({'error': 'Maximo 2000 contactos por importacion'}), 400

        db = get_db()
        if group_id:
            if not _group_assignable(session.get('user_id'), session.get('role'), group_id):
                return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
            group_id = int(group_id)

        created = 0
        skipped = 0
        seen = set()
        dial_country = _contact_country(g.user)
        for item in contacts:
            if not isinstance(item, dict):
                skipped += 1
                continue
            name = (str(item.get('name') or '').strip())[:100]
            phone = _contact_phone(str(item.get('phone') or '').strip(), dial_country)
            notes = (str(item.get('notes') or '').strip())[:255]
            if not name:
                name = phone or 'Sin nombre'
            if not phone:
                skipped += 1
                continue
            key = phone.lstrip('+').replace(' ', '').replace('-', '')
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            existing = db.execute(
                "SELECT id FROM contacts WHERE created_by=? AND REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') = ? LIMIT 1",
                (g.user['id'], key.lstrip('+'))
            ).fetchone()
            if existing:
                skipped += 1
                continue
            db.execute(
                "INSERT INTO contacts (name, phone, notes, remark, group_id, created_by) VALUES (?, ?, ?, ?, ?, ?)",
                (name, phone, notes, payload.get('remark', 'Contacto del dispositivo'), group_id, session.get('user_id'))
            )
            created += 1
        if created:
            work_watch.touch(db, 'contact')
        db.commit()
        return jsonify({'message': 'Contactos importados', 'created': created, 'skipped': skipped}), 201

    @app.route('/api/contacts/<int:contact_id>', methods=['PUT'])
    @login_required
    def update_contact(contact_id):
        data = request.get_json()
        db = get_db()
        contact = db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if not contact:
            return jsonify({'error': 'Contacto no encontrado'}), 404
        if not _can_manage_contact(contact):
            return jsonify({'error': 'No autorizado: solo puedes editar tus contactos o los de tu equipo'}), 403
        name = data.get('name', contact['name'])
        raw_phone = data.get('phone', contact['phone'])
        phone = _contact_phone(raw_phone, _contact_country(g.user)) if raw_phone and raw_phone != contact['phone'] else contact['phone']
        if not phone:
            return jsonify({'error': 'Teléfono inválido'}), 400
        notes = data.get('notes', contact['notes'])
        remark = data.get('remark', contact['remark'])
        group_id = data.get('group_id', contact['group_id'])
        # Validate only when the client explicitly (re)assigns a group; an absent
        # key keeps the current one untouched. Same team-shared visibility rule as
        # the dropdown, so any selectable group passes.
        if 'group_id' in data and data.get('group_id'):
            if not _group_assignable(session.get('user_id'), session.get('role'), data.get('group_id')):
                return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
        if group_id in ('', 0, '0'):
            group_id = None
        elif group_id is not None:
            try:
                group_id = int(group_id)
            except (TypeError, ValueError):
                group_id = None
        # An unchanged legacy value belongs only to this contact. Never write it back.
        old_app = contact['app_name'] or ''
        keep_app = 'app_name' not in data or data['app_name'] in (old_app, old_app.strip())
        app_name = None if keep_app else _contact_app_name(data['app_name'], _contact_apps(db))
        if not keep_app and app_name is None:
            return jsonify(error='APP no disponible para esta cuenta'), 403
        amount = _parse_money(data.get('amount', contact['amount']))
        discount_amount = _parse_money(data.get('discount_amount', contact['discount_amount']))
        payment_link = (str(data.get('payment_link', contact['payment_link'] or '') or '')).strip()
        email = (str(data.get('email', contact['email'] if 'email' in contact.keys() else '') or '')).strip()[:255]
        ckeys = contact.keys()
        follow_up_note = (str(data.get('follow_up_note', contact['follow_up_note'] if 'follow_up_note' in ckeys else '') or '')).strip()[:500]
        if 'next_follow_up_at' in data:
            next_follow_up_at = _parse_dt(data.get('next_follow_up_at'))
        else:
            raw_fu = contact['next_follow_up_at'] if 'next_follow_up_at' in ckeys else None
            next_follow_up_at = raw_fu.strftime('%Y-%m-%d %H:%M:%S') if hasattr(raw_fu, 'strftime') else raw_fu
        db.execute(
            "UPDATE contacts SET name=?, phone=?, notes=?, remark=?, group_id=?, app_name=CASE WHEN ? THEN app_name ELSE ? END, amount=?, discount_amount=?, payment_link=?, email=?, next_follow_up_at=?, follow_up_note=? WHERE id=?",
            (name, phone, notes, remark, group_id, keep_app, app_name, amount, discount_amount, payment_link, email,
             next_follow_up_at, follow_up_note, contact_id)
        )
        if follow_up_note and follow_up_note != (contact['follow_up_note'] or '').strip():
            work_watch.touch(db, 'note')
        db.commit()
        return jsonify({'message': 'Contacto actualizado'})

    @app.route('/api/contacts/<int:contact_id>', methods=['DELETE'])
    @login_required
    def delete_contact(contact_id):
        db = get_db()
        contact = db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if not contact:
            return jsonify({'error': 'Contacto no encontrado'}), 404
        if not _can_manage_contact(contact):
            return jsonify({'error': 'No autorizado: solo puedes eliminar tus contactos o los de tu equipo'}), 403
        db.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
        db.commit()
        return jsonify({'message': 'Contacto eliminado'})

    @app.route('/api/contacts/template', methods=['GET'])
    @login_required
    def download_contact_template():
        """Download a CSV template for bulk contact import."""
        import io as _io
        from flask import send_file

        buf = _io.StringIO()
        # Write UTF-8 BOM so Excel opens the file with correct encoding
        buf.write('\ufeff')
        writer = csv.writer(buf)
        writer.writerow(['name', 'phone', 'email', 'notes', 'remark', 'app_name', 'amount', 'discount_amount', 'payment_link', 'group'])
        writer.writerow([
            'Juan Perez',
            '5215512345678',
            'juan.perez@ejemplo.com',
            'Cliente interesado en promo MXN',
            'Dispuesto a pagar sin fondos',
            'App Recargas',
            '150.00',
            '20.00',
            'https://pago.ejemplo.com/juan',
            '',
        ])
        writer.writerow([
            'Maria Lopez',
            '5215587654321',
            'maria.lopez@ejemplo.com',
            'No molestar despues de las 20h',
            'No contactable',
            '',
            '',
            '',
            '',
            '',
        ])
        writer.writerow([
            'Carlos Ruiz',
            '5215511223344',
            'carlos.ruiz@ejemplo.com',
            '',
            'Promesa de pago',
            'App Prestamos',
            '1200.50',
            '100.00',
            'https://pago.ejemplo.com/carlos',
            '',
        ])

        data = buf.getvalue().encode('utf-8')
        return send_file(
            _io.BytesIO(data),
            as_attachment=True,
            download_name='plantilla_contactos.csv',
            mimetype='text/csv; charset=utf-8',
        )


    @app.route('/api/contacts/template-xlsx', methods=['GET'])
    @login_required
    def download_contact_template_xlsx():
        """Download an Excel (.xlsx) template for bulk contact import. The APP column
        carries a data-validation dropdown restricted to the configured apps visible
        to the current user, so uploaders can only pick a valid APP name."""
        from openpyxl import Workbook
        from openpyxl.worksheet.datavalidation import DataValidation
        from flask import send_file
        import io as _io

        wb = Workbook()
        ws = wb.active
        ws.title = 'Contactos'
        # Every field that is a <select>/dropdown in the contact editor has a
        # corresponding data-validation list here: remark (E), app_name (F), group (J).
        headers = ['name', 'phone', 'email', 'notes', 'remark', 'app_name',
                   'amount', 'discount_amount', 'payment_link', 'group']
        ws.append(headers)
        ws.append(['Juan Perez', '5215512345678', 'juan.perez@ejemplo.com',
                   'Cliente interesado en promo MXN', 'Dispuesto a pagar sin fondos',
                   '', '150.00', '20.00', 'https://pago.ejemplo.com/juan', ''])
        ws.append(['Maria Lopez', '', 'maria.lopez@ejemplo.com', '', 'No contactable',
                   '', '', '', '', ''])

        # remark dropdown
        dv_remark = DataValidation(type='list', formula1='"No contactable,Promesa de pago,Dispuesto a pagar sin fondos,No dispuesto a pagar"', allow_blank=True, showErrorMessage=True)
        dv_remark.error = 'Valor de nota no valido'
        dv_remark.errorTitle = 'Nota invalida'
        ws.add_data_validation(dv_remark)
        dv_remark.add('E2:E5000')

        db = get_db()

        def _write_list_sheet(sheet_name, values):
            """Write a hidden aux sheet holding a dropdown list and return the
            validation range formula. Lists are read live so they follow add/remove."""
            if not values:
                return None
            wsx = wb.create_sheet(sheet_name)
            wsx.sheet_state = 'hidden'
            for i, v in enumerate(values, start=1):
                wsx.cell(row=i, column=1, value=v)
            return '={}!$A$1:$A${}'.format(sheet_name, len(values))

        # app_name dropdown from configured apps (visible scope), hidden _APPS sheet so
        # it follows app additions/removals and is not limited to Excel's 255-char
        # inline-formula cap.
        apps = list(_contact_apps(db).values())
        app_formula = _write_list_sheet('_APPS', apps)
        if app_formula:
            dv_app = DataValidation(
                type='list', formula1=app_formula, allow_blank=True, showErrorMessage=True)
            dv_app.error = 'APP no configurada. Elija una de la lista.'
            dv_app.errorTitle = 'APP invalida'
            ws.add_data_validation(dv_app)
            dv_app.add('F2:F5000')

        # group dropdown: existing group names (groups are shared globally), hidden
        # _GROUPS sheet so it follows group additions/removals automatically.
        grows = db.execute("SELECT name FROM contact_groups ORDER BY LOWER(name)").fetchall()
        groups = [r['name'] for r in grows if r['name']]
        group_formula = _write_list_sheet('_GROUPS', groups)
        if group_formula:
            dv_group = DataValidation(
                type='list', formula1=group_formula, allow_blank=True, showErrorMessage=True)
            dv_group.error = 'Grupo no existente. Use un grupo de la lista o dejelo vacio.'
            dv_group.errorTitle = 'Grupo invalido'
            ws.add_data_validation(dv_group)
            dv_group.add('J2:J5000')

        for col, w in zip('ABCDEFGHIJ', [20, 18, 24, 30, 26, 18, 12, 16, 28, 22]):
            ws.column_dimensions[col].width = w

        buf = _io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name='plantilla_contactos.xlsx',
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )


    @app.route('/api/contacts/import', methods=['POST'])
    @login_required
    def import_contacts():
        if 'file' not in request.files:
            return jsonify({'error': 'No se ha subido ningun archivo'}), 400
        file = request.files['file']
        if file.filename == '':
            return jsonify({'error': 'Archivo vacio'}), 400
        if not (file.filename.endswith('.csv') or file.filename.endswith('.xlsx')):
            return jsonify({'error': 'Solo se aceptan archivos CSV o Excel (.xlsx)'}), 400
        group_id = (request.form.get('group_id') or '').strip() or None
        if group_id:
            try:
                group_id = int(group_id)
            except (TypeError, ValueError):
                group_id = None
        # Validate the target group is visible to the importing user (same
        # team-shared rule as the group dropdown, not just own groups).
        if group_id:
            if not _group_assignable(session.get('user_id'), session.get('role'), group_id):
                return jsonify({'error': 'El grupo seleccionado no existe o no tienes acceso'}), 400
        try:
            is_xlsx = file.filename.lower().endswith('.xlsx')
            if is_xlsx:
                from openpyxl import load_workbook
                wb = load_workbook(file.stream, data_only=True, read_only=True)
                ws = wb.active
                wb_rows = ws.iter_rows(values_only=True)
                header_row = next(wb_rows, None)
                # Take the first non-empty row as header (tolerate a title row above).
                while header_row is not None and not any((c is not None and str(c).strip() for c in header_row)):
                    header_row = next(wb_rows, None)
                headers = [str(c).strip() if c is not None else '' for c in (header_row or [])]
                def _cell_text(v):
                    return '' if v is None else str(v).strip()
                reader = ({headers[j]: _cell_text(cell) for j, cell in enumerate(row)}
                          for row in wb_rows)
            else:
                content = file.stream.read().decode('utf-8-sig')
                reader = csv.DictReader(io.StringIO(content))
            db = get_db()
            owner_id = g.user['id']
            imported = 0
            errors = []
            # Legal APP names for data validation: the app_name column must match one
            # of the configured (visible) APP->sender mappings, mirroring the /api/apps
            # dropdown and the Excel template data-validation list.
            legal_apps = _contact_apps(db)
            # Group name -> id map for per-row `group` assignment (groups are global).
            # Mirrors the group dropdown list in the Excel template.
            _grp_rows = db.execute("SELECT id, name FROM contact_groups").fetchall()
            group_by_name = {(r['name'] or '').strip().lower(): r['id'] for r in _grp_rows if r['name']}
            batch_group_id = group_id
            dial_country = _contact_country(g.user)
            for i, row in enumerate(reader, start=2):
                name = (row.get('name') or row.get('nombre') or '').strip()
                phone = _contact_phone((row.get('phone') or row.get('telefono') or row.get('tel') or '').strip(), dial_country)
                notes = (row.get('notes') or row.get('notas') or row.get('observaciones') or '').strip()
                remark = (row.get('remark') or row.get('nota') or '').strip()
                app_name = _contact_app_name(row.get('app_name') or row.get('app'), legal_apps)
                group_name = (row.get('group') or row.get('grupo') or '').strip()
                amount = _parse_money(row.get('amount') or row.get('monto'))
                discount_amount = _parse_money(row.get('discount_amount') or row.get('descuento'))
                payment_link = (row.get('payment_link') or row.get('link_pago') or row.get('url_pago') or '').strip()
                email = (row.get('email') or row.get('correo') or row.get('e-mail') or '').strip()[:255]
                # Per-row group name overrides the batch group dropdown; an unknown
                # group name is reported (validation list keeps it valid upstream).
                row_group_id = batch_group_id
                if group_name:
                    if group_name.lower() not in group_by_name:
                        errors.append(f"Fila {i}: grupo '{group_name}' no existe (use un grupo de la lista)")
                        continue
                    row_group_id = group_by_name[group_name.lower()]
                if not name or not phone:
                    errors.append(f"Fila {i}: nombre y telefono son requeridos")
                    continue
                if app_name is None:
                    errors.append(f"Fila {i}: APP no disponible para esta cuenta")
                    continue
                db.execute(
                    "INSERT INTO contacts (name, phone, notes, remark, group_id, app_name, amount, discount_amount, payment_link, email, created_by) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (name, phone, notes, remark, row_group_id, app_name, amount, discount_amount, payment_link, email, owner_id)
                )
                imported += 1
            if imported:
                work_watch.touch(db, 'contact')
            db.commit()
            result = {'imported': imported}
            if errors:
                result['errors'] = errors[:10]
            return jsonify(result), 201
        except Exception as e:
            return jsonify({'error': 'Error al procesar el archivo', 'error_id': _log_error(e)}), 400


    @app.route('/api/apps', methods=['GET'])
    @login_required
    def list_apps():
        """List the APP names visible to the current user, for the APP dropdown in
        the contact editor and CSV/Excel templates. Scope mirrors the APP->sender
        mappings: admin sees all apps; team_admin/member sees the apps of their own
        team plus the global (NULL team) system apps."""
        return jsonify(apps=list(_contact_apps(get_db()).values()))



    # ============================================================
    # Groups API
    # ============================================================

    @app.route('/api/groups', methods=['GET'])
    @login_required
    def list_groups():
        db = get_db()
        # Team-scoped visibility (same rule as contacts/sms/email): admin sees all,
        # team_admin sees their own team, member/custom role sees only their own.
        # Note: the WHERE references cg.created_by (not created_by) because the
        # LEFT JOIN to contacts also exposes a `created_by` column -> ambiguity.
        where, scope_params = _group_visible_where('cg', g.user['id'], g.user['role'])
        contact_where, contact_params = _contact_visible_where('c')
        groups = db.execute(
            "SELECT cg.*, COUNT(c.id) as contact_count "
        "FROM contact_groups cg "
        f"LEFT JOIN contacts c ON c.group_id = cg.id AND {contact_where} "
        "WHERE " + where + " "
            "GROUP BY cg.id "
            "ORDER BY cg.created_at DESC, cg.id DESC",
            contact_params + scope_params
        ).fetchall()
        return jsonify({'groups': [dict(gr) for gr in groups]})

    @app.route('/api/groups', methods=['POST'])
    @login_required
    def create_group():
        # Hard-enforce the 'groups' page permission (mirrors the menu editor so an
        # admin revoking "Grupos" genuinely blocks creating groups).
        if not has_page_permission(g.user, 'groups'):
            return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
        data = request.get_json()
        name = data.get('name', '').strip()
        description = data.get('description', '').strip()
        if not name:
            return jsonify({'error': 'El nombre del grupo es requerido'}), 400
        db = get_db()
        db.execute("INSERT INTO contact_groups (name, description, created_by) VALUES (?, ?, ?)",
                   (name, description, session['user_id']))
        db.commit()
        return jsonify({'message': 'Grupo creado'}), 201

    @app.route('/api/groups/<int:group_id>', methods=['PUT'])
    @login_required
    def update_group(group_id):
        if not has_page_permission(g.user, 'groups'):
            return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
        data = request.get_json()
        db = get_db()
        where, scope_params = _scope_where_unnamed(session.get('user_id'), session.get('role'))
        group = db.execute(
            "SELECT * FROM contact_groups WHERE id=? AND (" + where + ")",
            [group_id] + scope_params
        ).fetchone()
        if not group:
            return jsonify({'error': 'Grupo no encontrado'}), 404
        name = data.get('name', group['name'])
        description = data.get('description', group['description'])
        db.execute("UPDATE contact_groups SET name=?, description=? WHERE id=?", (name, description, group_id))
        db.commit()
        return jsonify({'message': 'Grupo actualizado'})

    @app.route('/api/groups/<int:group_id>', methods=['DELETE'])
    @login_required
    def delete_group(group_id):
        if not has_page_permission(g.user, 'groups'):
            return jsonify({'error': 'Permisos insuficientes: no tienes acceso al modulo de grupos'}), 403
        db = get_db()
        where, scope_params = _scope_where_unnamed(session.get('user_id'), session.get('role'))
        group = db.execute(
            "SELECT * FROM contact_groups WHERE id=? AND (" + where + ")",
            [group_id] + scope_params
        ).fetchone()
        if not group:
            return jsonify({'error': 'Grupo no encontrado'}), 404
        db.execute("UPDATE contacts SET group_id=NULL WHERE group_id=?", (group_id,))
        db.execute("DELETE FROM contact_groups WHERE id=?", (group_id,))
        db.commit()
        return jsonify({'message': 'Grupo eliminado'})


    @app.route('/api/contacts/<int:cid>/card', methods=['GET'])
    @login_required
    def contact_card(cid):
        """Return the full contact card (group name + activity stats) for a single
        contact. Applied to the caller's contact visibility scope. Returns
        {contact: {...}} or {contact: null}."""
        db = get_db()
        cwhere, cparams = _contact_visible_where("c")
        c = db.execute(
            "SELECT c.*, cg.name AS group_name FROM contacts c "
            "LEFT JOIN contact_groups cg ON c.group_id = cg.id "
            "WHERE c.id=? AND " + cwhere, [cid] + cparams).fetchone()
        if not c:
            return jsonify({'contact': None})
        cd = dict(c)
        stats = _contact_stats_map([cd])
        key = _phone_digits_tail(cd.get('phone'))
        s = stats.get(key, {})
        cd['sms_count'] = int(s.get('sms') or 0)
        cd['call_count'] = int(s.get('calls') or 0)
        cd['talk_time'] = int(s.get('talk_time') or 0)
        cd['email_count'] = int(s.get('emails') or 0)
        return jsonify({'contact': _row_with_dates(cd, ('created_at', 'next_follow_up_at'))})

    return SimpleNamespace(
        _contact_scope_for_group=_contact_scope_for_group,
        _contact_stats_map=_contact_stats_map,
        _contact_visible_where=_contact_visible_where,
        _group_visible_where=_group_visible_where,
        _group_assignable=_group_assignable,
        import_contacts=import_contacts,
    )
