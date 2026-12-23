"""VE business days. All amounts in integer micros, rates in integer bps."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import json
from uuid import uuid4
from cases import analytics, stages, rules
from cases.rules import integer, require
from core.time_utils import VE_TZ, ve_day_utc_bounds
from staff.attribution import payroll_people, payroll_bindings

CURRENCY = {'ve': 'USDT', 'bo': 'BOB'}


class Conflict(Exception):
    pass


def calendar_day(value):
    day = date.fromisoformat(value)
    require(day.isoformat() == value)
    return day


def period_key(cycle, lo, hi):
    start, end = calendar_day(lo), calendar_day(hi)
    require(0 <= (end - start).days <= 15)
    if cycle == 'weekly':
        require(start.weekday() == 0 and (end - start).days == 6)
        year, week, _ = start.isocalendar()
        return f'{year:04}-W{week:02}'
    require(cycle == 'semimonthly' and lo[:7] == hi[:7])
    require((start.day == 1 and end.day == 15) or (start.day == 16 and (end + timedelta(days=1)).day == 1))
    return lo[:7] + ('-H1' if start.day == 1 else '-H2')


def calculate_bonus(client, rule, spec, cc, bucket, part, fx):
    amount = part['collected_amount_micros']
    count = part['collected_count']
    bps = analytics.rate(part)
    ratio = analytics.count_rate(part)
    if spec.get('mode') == 'interval':
        hit = rules.interval_tier(
            spec,
            dict(
                country=cc,
                bucket=bucket,
                collected_amount_micros=amount,
                collected_count=count,
                recovery_rate_bps=bps,
                count_recovery_rate_bps=ratio,
            ),
        )
        if not hit:
            return
        metric, tier = hit
    else:
        metric = spec.get('metric')
        value = amount if metric == 'collected_amount' else min(10000, bps)
        tier = next(
            (t for t in spec.get('buckets', {}).get(bucket, []) if t['min'] <= value <= t['max']), None
        )
        if not tier:
            return
    src, dst = client['currency'], CURRENCY[cc]
    raw = amount * tier['rate_bps'] // 10000
    fixed = tier['flat_bonus_micros'] + count * tier.get('per_case_bonus_micros', 0)
    rate = 1000000 if src == dst else fx.get((src, dst))
    missing = bool(raw and not rate)
    commission = raw * (rate or 0) // 1000000
    return dict(
        **part,
        client_code=client['code'],
        stage=bucket,
        country=cc,
        metric=metric,
        rule_id=rule['id'],
        recovery_rate_bps=bps,
        count_recovery_rate_bps=ratio,
        currency=dst,
        from_currency=src,
        fx_rate_micros=rate,
        commission_raw=raw,
        commission_micros=commission,
        fixed_micros=fixed,
        tier=tier,
        missing_fx=missing,
        missing_pair=f'{src}/{dst}' if missing else '',
        bonus_micros=integer(commission + fixed),
    )


def bonuses(db, team, lo, hi, people):
    fx = {
        (r['from_currency'], r['to_currency']): r['rate_micros']
        for r in db.execute('SELECT * FROM payroll_fx_rates WHERE team_id=?', (team,)).fetchall()
    }
    result = defaultdict(lambda: defaultdict(list))
    for client in db.execute(
        "SELECT id,code,currency FROM case_clients WHERE team_id=? ORDER BY code", (team,)
    ).fetchall():
        cid = client['id']
        groups = defaultdict(
            lambda: dict(
                assigned_count=0, assigned_amount_micros=0, collected_count=0, collected_amount_micros=0
            )
        )
        match = None
        rows = analytics.performance_rows(db, team, cid, lo, hi)
        for r in iter(rows.fetchone, None):
            pid = r['staff_profile_id']
            if pid not in people or r['state'] not in ('active', 'matched'):
                continue
            if match is None:
                match = stages.matcher(db, team, lo, hi, client_id=cid)
            key = match(r['account_id'], r['day'], pid)
            part = groups[pid, r['day'], key]
            part[r['metric'] + '_count'] += 1
            part[r['metric'] + '_amount_micros'] += r['amount']
        if groups:
            rule, spec = analytics.select_rule(db, team, cid, 'bonus_tiers', None)
            for (pid, d, key), part in sorted(groups.items()):
                details = result[pid][d]
                hit = calculate_bonus(client, rule, spec, people[pid]['country'], key, part, fx)
                if hit:
                    details.append(hit)
    return result


def spans(rows, key):
    result = defaultdict(list)
    for r in rows:
        result[r[key]].append(
            (
                datetime.fromisoformat(str(r['started_at'])),
                datetime.fromisoformat(str(r['ended_at'])) if r['ended_at'] else datetime.max,
                r,
            )
        )
    return result


def daily(day, cc, bindings, history, rates, old, details):
    lo, hi = map(datetime.fromisoformat, ve_day_utc_bounds(day, day))
    active = [r for start, end, r in bindings if start < hi and end > lo]
    last = max((end for start, end, _ in bindings if lo <= end < hi), default=None) if active else None
    stage = next(
        (s for b in active for start, end, s in history[b['account_id']] if start < hi and end > lo), None
    )
    sid = stage['stage_id'] if stage else None
    rate = next((v for d, v in rates[sid, cc] if d <= day), 0) if active else 0
    ruling = 'none'
    if last:
        ruling = old['unbind_ruling'] if old and old['ruled_by'] is not None else 'pending'
    factor = {'full': 0, 'half': 1}.get(ruling, 2) if active else 0
    return dict(
        work_date_ve=day,
        bound=int(bool(active)),
        account_username=', '.join(dict.fromkeys(b['username'] for b in active)),
        stage_id=sid,
        stage_code=stage['code'] if stage else '',
        client_code=(stage['client_code'] or '') if stage else '',
        unbound_today=int(bool(last)),
        unbind_time_ve=last.replace(tzinfo=timezone.utc).astimezone(VE_TZ).strftime('%H:%M') if last else '',
        unbind_ruling=ruling,
        rate_micros=rate,
        base_micros=rate * factor // 2,
        bonus_micros=integer(sum(h['bonus_micros'] for h in details)),
        bonus_detail_json=rules.encode(details),
        factor=factor,
    )


def upsert(db, table, data, unique, immutable):
    # A period has at most 16 days. Write one employee's days in a single
    # statement, below even SQLite's legacy 999-parameter limit.
    rows = data if isinstance(data, list) else [data]
    keys = list(rows[0])
    columns = ','.join(keys)
    marks = '(' + ','.join('?' for _ in keys) + ')'
    values = ','.join([marks] * len(rows))
    changes = ','.join(f'{k}=excluded.{k}' for k in keys if k not in immutable)
    db.execute(
        f"INSERT INTO {table} ({columns}) VALUES {values} ON CONFLICT ({unique}) DO UPDATE SET {changes}",
        tuple(row[k] for row in rows for k in keys),
    )


def recalculate(db, period, only=None):
    team, key, lo, hi = (period[k] for k in ('team_id', 'id', 'date_from', 'date_to'))
    start, end = ve_day_utc_bounds(lo, hi)
    now = datetime.utcnow()
    existing = {
        r['profile_id']: dict(r)
        for r in db.execute(
            'SELECT * FROM payroll_entries WHERE team_id=? AND period_id=?', (team, key)
        ).fetchall()
    }
    people = {
        pid: p
        for pid, p in payroll_people(db, team).items()
        if (only is None or only == pid) and existing.get(pid, {}).get('status', 'draft') == 'draft'
    }
    if only and only not in people:
        raise Conflict
    bindings = spans(payroll_bindings(db, team, start, end), 'profile_id')
    history = spans(
        db.execute(
            """SELECT h.*,s.code,c.code AS client_code FROM case_account_stages h
        JOIN case_stages s ON s.id=h.stage_id AND s.team_id=h.team_id
        LEFT JOIN case_clients c ON c.id=s.client_id AND c.team_id=h.team_id
        WHERE h.team_id=? AND h.started_at<? AND (h.ended_at IS NULL OR (h.ended_at>? AND h.ended_at>h.started_at))
        ORDER BY h.started_at DESC,h.id DESC""",
            (team, end, start),
        ).fetchall(),
        'account_id',
    )
    rates = defaultdict(list)
    for r in db.execute(
        'SELECT * FROM payroll_daily_rates WHERE team_id=? AND effective_from<=? ORDER BY effective_from DESC',
        (team, hi),
    ).fetchall():
        rates[r['stage_id'], r['country']].append((r['effective_from'], r['daily_base_micros']))
    earned = bonuses(db, team, lo, hi, people)
    prior = {
        (r['entry_id'], r['work_date_ve']): r
        for r in db.execute(
            'SELECT entry_id,work_date_ve,ruled_by,unbind_ruling FROM payroll_daily_items WHERE team_id=? AND period_id=?',
            (team, key),
        ).fetchall()
    }
    first = calendar_day(lo)
    dates = [(first + timedelta(days=i)).isoformat() for i in range((calendar_day(hi) - first).days + 1)]
    for pid, p in people.items():
        if pid not in existing and pid not in bindings and pid not in earned:
            continue
        old = existing.get(pid, {})
        eid = old.get('id') or uuid4().hex
        cc = p['country']
        days = [
            daily(d, cc, bindings[pid], history, rates, prior.get((eid, d)), earned[pid][d]) for d in dates
        ]
        base = integer(sum(d['base_micros'] for d in days))
        bonus = integer(sum(d['bonus_micros'] for d in days))
        data = dict(
            id=eid,
            team_id=team,
            period_id=key,
            profile_id=pid,
            lead_id=p['lead_id'],
            country=cc,
            currency=CURRENCY[cc],
            payable_days_halves=sum(d.pop('factor') for d in days),
            base_total_micros=base,
            bonus_total_micros=bonus,
            pending_unbind_count=sum(d['unbind_ruling'] == 'pending' for d in days),
            missing_fx=int(any(h['missing_fx'] for hits in earned[pid].values() for h in hits)),
            net_total_micros=integer(
                max(0, base + bonus + old.get('allowance_micros', 0) - old.get('deduction_micros', 0))
            ),
            created_at=now,
            updated_at=now,
        )
        upsert(
            db,
            'payroll_entries',
            data,
            'period_id,profile_id',
            {'id', 'team_id', 'period_id', 'profile_id', 'created_at'},
        )
        items = [
            dict(d, id=uuid4().hex, team_id=team, entry_id=eid, period_id=key, profile_id=pid, updated_at=now)
            for d in days
        ]
        upsert(
            db,
            'payroll_daily_items',
            items,
            'entry_id,work_date_ve',
            {'id', 'entry_id', 'period_id', 'team_id', 'profile_id', 'work_date_ve'},
        )
    db.execute('UPDATE payroll_periods SET updated_at=? WHERE team_id=? AND id=?', (now, team, key))
