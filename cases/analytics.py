"""Read-only case queues and simulations. Never join payments by case number."""

import csv
import io
import re
from collections import defaultdict
from datetime import datetime, date, timedelta, timezone

from core.time_utils import VE_TZ
from staff.attribution import case_staff
from . import rules
from .rules import require, label

CASE_LIMIT = 5000


class QueueTooLarge(Exception):
    """Do not silently truncate the candidate set before sorting."""


def period(args, now, queue):
    today = now.replace(tzinfo=timezone.utc).astimezone(VE_TZ).date()
    start = today - timedelta(days=29) if queue else today.replace(day=1)
    lo, hi = args.get('date_from') or start.isoformat(), args.get('date_to') or today.isoformat()
    require(all(date.fromisoformat(d).isoformat() == d for d in (lo, hi)) and lo <= hi)
    return lo, hi


def select_rule(db, team, cid, kind, rid):
    sql = """SELECT id,name,version,spec_json FROM case_rule_versions
             WHERE team_id=? AND (client_id=? OR client_id IS NULL) AND kind=?"""
    params = [team, cid, kind]
    if rid:
        sql += ' AND id=?'
        params.append(label(rid))
    else:
        sql += ' AND is_active=1 ORDER BY client_id IS NULL LIMIT 1'
    row = db.execute(sql, params).fetchone()
    if not row:
        if rid:
            raise PermissionError
        return None, {}
    return {k: row[k] for k in ('id', 'name', 'version')}, rules.validate(kind, row['spec_json'])


def signals(db, team, tails, now):
    latest, promises = {}, set()
    if not tails:
        return latest, promises
    cutoff = now - timedelta(days=90)
    # Restrict all reads by indexed creator and time. Old overdue promises
    # remain relevant even when the contact is older than the touch window.
    for table, stamp, extra, condition in (
        ('sms_records', 'created_at', '0', "status<>'failed'"),
        ('voice_records', 'coalesce(initiated_at,created_at)', '0', '1=1'),
        (
            'contacts',
            'created_at',
            "CASE WHEN remark='Promesa de pago' AND next_follow_up_at<? THEN 1 ELSE 0 END",
            '1=1',
        ),
    ):
        overdue = table == 'contacts'
        params = ([now] if overdue else []) + [team, team, cutoff, now]
        window = f'{stamp} BETWEEN ? AND ?'
        if overdue:
            window += " OR (remark='Promesa de pago' AND next_follow_up_at<?)"
            params.append(now)
        # PostgreSQL aggregates before crossing the connection. SQLite
        # streams the scoped rows so it needn't bind thousands of parameters.
        phone = "right(regexp_replace(phone,'[^0-9]','','g'),10)" if db.db_type == 'postgres' else 'phone'
        sql = f"""SELECT {phone} AS tail,{stamp} AS touched,{extra} AS overdue FROM {table}
            WHERE created_by IN (SELECT id FROM users WHERE team_creator_id=? UNION ALL SELECT id FROM users WHERE id=?)
            AND ({condition}) AND ({window})"""
        if db.db_type == 'postgres':
            sql = f"""SELECT tail,max(touched) AS touched,max(overdue) AS overdue FROM ({sql}) scoped
                    WHERE tail=ANY(?) GROUP BY tail"""
            params.append(list(tails))
        cursor = db.execute(sql, params)
        for row in iter(cursor.fetchone, None):
            tail = re.sub('[^0-9]', '', row['tail'] or '')[-10:]
            if tail not in tails:
                continue
            if row['overdue']:
                promises.add(tail)
            if row['touched']:
                at = datetime.fromisoformat(str(row['touched']))
                if cutoff <= at <= now and at > latest.get(tail, datetime.min):
                    latest[tail] = at
    return latest, promises


def positive(value, maximum):
    require(re.fullmatch('[0-9]{1,10}', value) and 1 <= int(value) <= maximum)
    return int(value)


def priority(db, team, cid, args, now):
    lo, hi = period(args, now, True)
    page = positive(args.get('page', '1'), 2147483647)
    size = positive(args.get('per_page', '50'), 100)
    only = args.get('only_open', '1')
    require(only in ('0', '1'))
    rule, spec = select_rule(db, team, cid, 'priority_scoring', args.get('rule_version_id'))
    where = "team_id=? AND client_id=? AND assigned_date BETWEEN ? AND ? AND status<>'voided'"
    values = [team, cid, lo, hi]
    if only == '1':
        where += " AND status='active'"
    for key in ('bucket', 'staff_profile_id', 'lead_id'):
        if args.get(key):
            where += f' AND {key}=?'
            values.append(positive(args[key], 2147483647) if key == 'lead_id' else label(args[key]))
    rows = db.execute(
        f"""SELECT id,external_case_id,debtor_name,phone_tail,dpd,bucket,
        coalesce(total_due_micros,principal_micros,0) AS base_due_micros,assigned_date,due_date,
        staff_profile_id,lead_id,status FROM case_assignments WHERE {where} LIMIT {CASE_LIMIT+1}""",
        values,
    ).fetchall()
    if len(rows) > CASE_LIMIT:
        raise QueueTooLarge
    paid = defaultdict(int)
    for pos in range(0, len(rows), 400):
        ids = [r['id'] for r in rows[pos : pos + 400]]
        marks = ','.join('?' for _ in ids)
        for r in db.execute(
            f"""SELECT assignment_id,paid_amount_micros FROM case_repayments
            WHERE team_id=? AND client_id=? AND match_status='matched' AND assignment_id IN ({marks})""",
            (team, cid, *ids),
        ).fetchall():
            paid[r['assignment_id']] += r['paid_amount_micros']
    items = []
    for raw in rows:
        r = dict(raw)
        r['paid_micros'] = paid[r['id']]
        r['remaining_micros'] = max(0, r['base_due_micros'] - r['paid_micros'])
        if only == '0' or r['remaining_micros']:
            items.append(r)
    latest, promises = signals(db, team, {r['phone_tail'] for r in items if r['phone_tail']}, now)
    today = now.replace(tzinfo=timezone.utc).astimezone(VE_TZ).date()
    staff = case_staff(db, team)
    leads = lead_names(db, team)
    for r in items:
        tail = r['phone_tail']
        days = (
            (now - latest[tail]).days
            if tail in latest
            else (today - date.fromisoformat(r['assigned_date'])).days
        )
        days = min(30, max(days, 0))
        amount = r['remaining_micros']
        band = 'small' if amount < 100_000_000 else 'medium' if amount < 500_000_000 else 'large'
        parts = dict(
            dpd_score=spec.get('dpd_weights', {}).get(r['bucket'], 0),
            amount_score=spec.get('amount_weights', {}).get(band, 0),
            no_touch_score=days * spec.get('no_touch_days_bonus', 0),
            promise_overdue_score=spec.get('promise_overdue_bonus', 0) if tail in promises else 0,
        )
        person = staff.get(r['staff_profile_id'], {})
        r.update(
            staff_number=person.get('number'),
            staff_name=person.get('full_name'),
            lead_name=leads.get(r['lead_id']),
            priority_score=sum(parts.values()),
            score_breakdown=parts,
            no_touch_days=days,
            promise_overdue=tail in promises,
        )
    items.sort(key=lambda r: (-r['priority_score'], -r['remaining_micros'], -(r['dpd'] or 0), r['id']))
    return dict(
        rule=rule,
        date_from=lo,
        date_to=hi,
        total=len(items),
        page=page,
        per_page=size,
        staff=list(staff.values()),
        items=items[(page - 1) * size : page * size],
    )


def lead_names(db, team):
    return {
        r['id']: r['name']
        for r in db.execute(
            """SELECT id,coalesce(nullif(full_name,''),username) AS name
        FROM users WHERE team_creator_id=? AND role='data_agent'""",
            (team,),
        ).fetchall()
    }


def totals():
    return dict(
        assigned_count=0,
        assigned_amount_micros=0,
        collected_count=0,
        collected_amount_micros=0,
        bonus_micros=0,
    )


def rate(row):
    assigned = row['assigned_amount_micros']
    return row['collected_amount_micros'] * 10000 // assigned if assigned else 0


def performance(db, team, cid, args, now):
    lo, hi = period(args, now, False)
    group = args.get('group_by', 'staff')
    require(group in ('staff', 'lead'))
    rule, spec = select_rule(db, team, cid, 'bonus_tiers', args.get('rule_version_id'))
    staff, leads = case_staff(db, team), lead_names(db, team)
    groups = defaultdict(lambda: defaultdict(totals))
    summary = dict(unmatched_count=0, unmatched_amount_micros=0, **totals())
    params = (team, cid, lo, hi)
    rows = db.execute(
        """SELECT staff_profile_id,lead_id,bucket,status AS state,
        coalesce(total_due_micros,principal_micros,0) AS amount,'assigned' AS metric
        FROM case_assignments WHERE team_id=? AND client_id=? AND assigned_date BETWEEN ? AND ? AND status<>'voided'
        UNION ALL SELECT r.staff_profile_id,r.lead_id,a.bucket,r.match_status,r.paid_amount_micros,'collected'
        FROM case_repayments r LEFT JOIN case_assignments a ON a.team_id=r.team_id AND a.client_id=r.client_id
        AND a.id=r.assignment_id WHERE r.team_id=? AND r.client_id=? AND r.paid_date_ve BETWEEN ? AND ?
        AND r.match_status<>'voided'""",
        params + params,
    )
    for row in iter(rows.fetchone, None):
        bucket = row['bucket'] or ''
        if args.get('bucket') and args['bucket'] != bucket:
            continue
        pid = row['staff_profile_id']
        key = pid if group == 'staff' else row['lead_id']
        if row['state'] not in ('active', 'matched') or not pid or key is None:
            summary['unmatched_count'] += 1
            summary['unmatched_amount_micros'] += row['amount']
            continue
        part = groups[key][bucket]
        part[row['metric'] + '_count'] += 1
        part[row['metric'] + '_amount_micros'] += row['amount']
    items = []
    for key in sorted(groups):
        item = totals()
        buckets = []
        for bucket, part in sorted(groups[key].items()):
            bps = rate(part)
            if bucket in spec.get('buckets', {}):
                part['bonus_micros'] = rules.simulate(
                    spec,
                    dict(
                        bucket=bucket,
                        recovery_rate_bps=min(10000, bps),
                        collected_amount_micros=part['collected_amount_micros'],
                    ),
                )
            for field, value in part.items():
                item[field] += value
                summary[field] += value
            buckets.append(dict(bucket=bucket, recovery_rate_bps=bps, **part))
        if group == 'staff':
            person = staff.get(key, {})
            item.update(
                staff_profile_id=key, staff_name=person.get('full_name'), staff_number=person.get('number')
            )
        else:
            item.update(lead_id=key, lead_name=leads.get(key))
        items.append(dict(**item, buckets=buckets, recovery_rate_bps=rate(item)))
    summary['recovery_rate_bps'] = rate(summary)
    return dict(rule=rule, group_by=group, date_from=lo, date_to=hi, items=items, summary=summary)


def csv_export(report):
    buf = io.StringIO(newline='')
    cols = [
        'staff_profile_id',
        'staff_number',
        'staff_name',
        'lead_id',
        'lead_name',
        *totals(),
        'recovery_rate_bps',
        'buckets',
    ]
    writer = csv.writer(buf)
    writer.writerow(cols)
    for row in report['items']:

        def cell(key):
            v = row.get(key)
            if key == 'buckets':
                return rules.encode(v)
            if isinstance(v, str) and v.lstrip().startswith(('=', '+', '-', '@')):
                return "'" + v
            return v

        writer.writerow([cell(k) for k in cols])
    return ('\ufeff' + buf.getvalue()).encode('utf-8')


def portable(data):
    if isinstance(data, dict):
        return {k: portable(v) for k, v in data.items()}
    if isinstance(data, list):
        return [portable(v) for v in data]
    return str(data) if type(data) is int and abs(data) > 2**53 - 1 else data
