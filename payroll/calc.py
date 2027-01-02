"""VE business days. All amounts in integer micros, rates in integer bps."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import re
from calendar import monthrange
from cases import analytics, stages, rules
from cases.rules import integer, require, signed
from core.time_utils import VE_TZ, ve_day_utc_bounds
from staff.attribution import payroll_people, payroll_bindings, payroll_schedules

CURRENCY = rules.BONUS_CURRENCY
DOUBLE_PAY_HOLIDAYS = ('12-25', '01-01')


def holiday_multiplier(day, attendance, as_of):
    return 2 if day <= as_of and attendance == 'present' and day[5:] in DOUBLE_PAY_HOLIDAYS else 1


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


def today():
    return datetime.utcnow().replace(tzinfo=timezone.utc).astimezone(VE_TZ).date()


def period(cycle, day):
    if cycle == 'weekly':
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=6)
    else:
        require(cycle == 'semimonthly')
        start = day.replace(day=1 if day.day <= 15 else 16)
        end = day.replace(day=15 if day.day <= 15 else monthrange(day.year, day.month)[1])
    lo, hi = start.isoformat(), end.isoformat()
    return dict(cycle=cycle, period_key=period_key(cycle, lo, hi), date_from=lo, date_to=hi)


def periods(cycle, day):
    result = []
    for _ in range(26):
        result.append(period(cycle, day))
        day = calendar_day(result[-1]['date_from']) - timedelta(days=1)
    return result


def selected(args, day):
    cycle = args.get('cycle', 'weekly')
    key = args.get('period', args.get('period_key'))
    if 'date_from' in args or 'date_to' in args:
        dates_key = period_key(cycle, args.get('date_from'), args.get('date_to'))
        require(key is None or key == dates_key)
        key = dates_key
    if key is not None:
        if cycle == 'weekly':
            require(re.fullmatch(r'[0-9]{4}-W[0-9]{2}', key))
            day = date.fromisocalendar(int(key[:4]), int(key[-2:]), 1)
        else:
            require(re.fullmatch(r'[0-9]{4}-[0-9]{2}-H[12]', key))
            day = calendar_day(key[:7] + ('-01' if key.endswith('1') else '-16'))
    result = period(cycle, day)
    require(key is None or key == result['period_key'])
    return result


LEAD_HALVES = {'present': 2, 'half': 1, 'off': 0, 'absent': 0}


def lead_calendar(period):
    start = calendar_day(period['date_from'])
    n = (calendar_day(period['date_to']) - start).days + 1
    return [(start + timedelta(days=i)).isoformat() for i in range(n)]


def lead_inputs(db, team, period, lead_id=None):
    configs, marks = {}, {}
    scope = ' AND lead_id=?' if lead_id is not None else ''
    extra = (lead_id,) if lead_id is not None else ()
    for r in db.execute(
        """SELECT * FROM payroll_lead_configs WHERE team_id=? AND cycle_type=?
           AND effective_from<=?""" + scope + ' ORDER BY effective_from DESC',
        (team, period['cycle'], period['date_to'], *extra),
    ).fetchall():
        configs.setdefault((r['lead_id'], r['country']), r)
    for r in db.execute(
        """SELECT lead_id,work_date_ve,attendance FROM payroll_lead_daily_marks
           WHERE team_id=? AND work_date_ve BETWEEN ? AND ?""" + scope,
        (team, period['date_from'], period['date_to'], *extra),
    ).fetchall():
        marks[r['lead_id'], r['work_date_ve']] = r['attendance']
    return configs, marks


def lead_pay(period, group, config, marks, as_of):
    dates = lead_calendar(period)
    start = calendar_day(dates[0])
    base_days = 7 if period['cycle'] == 'weekly' else monthrange(start.year, start.month)[1]
    mode = config['pay_mode'] if config else None
    daily_target = config['daily_points_target_hundredths'] if config else 0
    base = config['period_base_micros'] if config else 0
    denominator = daily_target * base_days
    halves = 0
    if mode == 'protected':
        for day in dates:
            if config['effective_from'] <= day <= as_of:
                status = marks.get((group['lead_id'], day), 'present')
                halves += LEAD_HALVES[status] * holiday_multiplier(day, status, as_of)
        salary = base * halves // (2 * base_days)
    else:
        salary = base * group['actual_points_hundredths'] // denominator if denominator else 0
    return dict(
        pay_mode=mode,
        period_base_days=base_days,
        lead_worked_days_halves=halves,
        period_points_target_hundredths=daily_target * len(dates),
        points_denominator_hundredths=denominator,
        period_base_micros=base,
        missing_config=not config,
        points_salary_micros=integer(salary),
        lead_total_micros=signed(salary + group['tl_bonus_micros']),
    )


def calculate_bonus(client, rule, spec, cc, bucket, part):
    if spec.get('mode') != 'interval':
        return None
    bps = analytics.rate(part)
    ratio = analytics.count_rate(part)
    hit = rules.interval_tier(
        spec,
        dict(
            country=cc,
            bucket=bucket,
            collected_amount_micros=part['collected_amount_micros'],
            collected_count=part['collected_count'],
            recovery_rate_bps=bps,
            count_recovery_rate_bps=ratio,
        ),
    )
    if not hit:
        return None
    metric, tier = hit
    return dict(
        **part,
        client_code=client['code'],
        stage=bucket,
        country=cc,
        metric=metric,
        rule_id=rule['id'],
        recovery_rate_bps=bps,
        count_recovery_rate_bps=ratio,
        currency=CURRENCY[cc],
        client_currency=client['currency'],
        tier=tier,
        bonus_micros=signed(tier['bonus_micros']),
    )


def bonuses(db, team, lo, hi, people, hints, marks, excluded):
    percentages = {}
    performance = defaultdict(list)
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
            if r['metric'] == 'collected' and (r['state'] != 'matched' or not pid):
                hints['unmatched_count'] += 1
                continue
            if r['state'] not in ('active', 'matched'):
                continue
            if match is None:
                match = stages.matcher(db, team, lo, hi, client_id=cid)
            key = analytics.performance_stage(r, match)
            if key == stages.UNASSIGNED and r['metric'] == 'collected':
                hints['unassigned_stage_count'] += 1
            if pid not in people:
                continue
            part = groups[pid, r['day'], key]
            part[r['metric'] + '_count'] += r['count']
            part[r['metric'] + '_amount_micros'] += r['amount']
        if groups or marks:
            resolver = analytics.BonusResolver(db, team, cid, lo, hi)
            for d in {k[1] for k in marks} | {k[1] for k in groups}:
                for bucket, cc in resolver.keys:
                    entry = resolver.resolve(d, bucket, cc)[1]
                    if entry.get('tl_mode') == 'percent':
                        percentages[d, client['code'], bucket, cc] = entry['tl_rate_bps']
            best = {}
            for (pid, d, key), part in sorted(groups.items()):
                cc = people[pid]['country']
                rule, _, entry, cut = resolver.resolve(d, key, cc)
                metrics = dict(
                    **part,
                    recovery_rate_bps=analytics.rate(part),
                    count_recovery_rate_bps=analytics.count_rate(part),
                )
                metric = entry.get('metric', 'collected_amount')
                row = dict(
                    **metrics,
                    client_code=client['code'],
                    client_currency=client['currency'],
                    stage=key,
                    metric=metric,
                    candidate=False, internal_candidate=False, external_candidate=None, external_top_value=None,
                )
                performance[pid, d].append(row)
                if (pid, d) in excluded:
                    continue
                if key != stages.UNASSIGNED:
                    best.setdefault((d, key), []).append(row)
                spec = dict(mode='interval', entries=[entry]) if entry and not entry.get('legacy') else {}
                hit = calculate_bonus(client, rule, spec, cc, key, part)
                if hit:
                    hit.update(effective_from=rule['effective_from'], reduction_bps=cut)
                    result[pid][d].append(hit)
            benchmarks = analytics.external_benchmarks(db, team, cid, lo, hi) if best else {}
            for key, rows in best.items():
                # Never compare counts, money and percentages against each other.
                metrics_used = {r['metric'] for r in rows}
                metric = next(iter(metrics_used)) if len(metrics_used) == 1 else 'collected_amount'
                field = rules.METRICS[metric]
                highest = max(r[field] for r in rows)
                external = max((r[field] for r in benchmarks.get(key, ())), default=None)
                for row in rows:
                    row['rank_metric'] = metric
                    internal = row[field] == highest
                    row['internal_candidate'] = internal
                    row['external_top_value'] = external
                    if external is not None:
                        row['external_candidate'] = internal and row[field] >= external
                    row['candidate'] = internal if external is None else row['external_candidate']
    return result, performance, percentages


def commission(day, cc, percentages):
    # Pool contributions at the same rate before flooring. Rank is paid once.
    bases = defaultdict(int)
    fixed = 0
    for hit in day['bonus_detail']:
        rate = percentages.get((day['work_date_ve'], hit['client_code'], hit['stage'], cc))
        if rate is None:
            value = hit['tier'].get('tl_bonus_micros', 0)
            fixed += value * day.get('holiday_multiplier', 1) if value > 0 else value
        else:
            bases[rate] += hit['bonus_micros']
    rate = percentages.get((day['work_date_ve'], day['client_code'], day['stage_code'], cc))
    if rate is not None:
        bases[rate] += day['rank_bonus_micros']
    return signed(fixed + sum(value * rate // 10000 for rate, value in bases.items()))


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


def daily(day, cc, bindings, history, rates, decision, details, bounds, as_of=None, attendance=None, custom_base_micros=None):
    # Keep the full calendar but never project open bindings or bonuses beyond VE today.
    if day > (as_of or today().isoformat()):
        bindings, details = (), []
    lo, hi = bounds
    cutoff = lo + timedelta(hours=9, minutes=30)
    overlap = [
        (end, r) for start, end, r in bindings
        if start < hi and end > lo and not (
            end < hi and (r['end_reason'] in ('no_checkin_unbind','schedule_off_unbind','schedule_absent_unbind','schedule_missing_unbind')
                          or (r['end_reason'] == 'morning_unbind' and end <= cutoff))
        )
    ]
    active = [r for _, r in overlap]
    last = max((end for end, _ in overlap if lo < end < hi), default=None)
    stage = next(
        (s for b in active for start, end, s in history[b['account_id']] if start < hi and end > lo), None
    )
    sid = stage['stage_id'] if stage else None
    rate = next((v for d, v in rates[sid, cc] if d <= day), 0) if active else 0
    ruling = (decision or 'pending') if last else 'none'
    if not attendance and not active and any(lo<=end<hi and row['end_reason']=='no_checkin_unbind'
                                              for _,end,row in bindings):
        attendance = 'absent'
    attendance = attendance or 'present'
    if ruling == 'half' and attendance != 'off':
        attendance = 'absent'
    if ruling != 'half':
        custom_base_micros = None
    eligible = attendance == 'present' and ruling != 'full'
    if not eligible:
        details = []
    multiplier = holiday_multiplier(day, attendance, as_of or today().isoformat()) if eligible else 1
    factor = 2 if active and eligible else 0
    base = integer(rate * multiplier) if factor else 0
    if ruling == 'half' and attendance != 'off':
        base = rate // 2 if custom_base_micros is None else custom_base_micros
    return dict(
        work_date_ve=day,
        attendance=attendance,
        custom_base_micros=custom_base_micros,
        holiday_multiplier=multiplier,
        bound=int(bool(active)),
        account_count=len({b['account_id'] for b in active}),
        account_username=', '.join(dict.fromkeys(b['username'] for b in active)),
        stage_id=sid,
        stage_code=stage['code'] if stage else '',
        client_code=(stage['client_code'] or '') if stage else '',
        unbound_today=int(bool(last)),
        unbind_time_ve=last.replace(tzinfo=timezone.utc).astimezone(VE_TZ).strftime('%H:%M') if last else '',
        unbind_ruling=ruling,
        rate_micros=rate,
        base_micros=base,
        bonus_micros=signed(sum(h['bonus_micros'] for h in details)),
        bonus_detail=details,
        factor=factor,
    )


def ledger(db, team, period, person=None, *, portal=False, as_of=None):
    """Calculate one shared day model without materializing periods or pay rows."""
    lo, hi = period['date_from'], period['date_to']
    as_of = as_of or today().isoformat()
    start, end = ve_day_utc_bounds(lo, hi)
    people = {person['id']: person} if person else payroll_people(db, team)
    hints = dict(unmatched_count=0, unassigned_stage_count=0)
    leads = analytics.lead_names(db, team)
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
    settings = {
        (r['stage_id'], r['country']): dict(r)
        for r in db.execute('SELECT * FROM payroll_stage_settings WHERE team_id=?', (team,)).fetchall()
    }
    scope = ' WHERE team_id=? AND work_date_ve BETWEEN ? AND ?'
    params = (team, lo, hi)
    if person:
        scope += ' AND profile_id=?'
        params += (person['id'],)
    marks = {
        (r['profile_id'], r['work_date_ve']): dict(r)
        for r in db.execute('SELECT * FROM payroll_daily_marks' + scope, params).fetchall()
    }
    schedules = payroll_schedules(db, team, lo, hi, person['id'] if person else None)
    rulings = {
        (r['profile_id'], r['work_date_ve']): dict(r)
        for r in db.execute('SELECT * FROM payroll_unbind_rulings' + scope, params).fetchall()
    }
    changes = defaultdict(list)
    for row in db.execute(
        'SELECT * FROM payroll_adjustments' + scope + ' AND voided_at IS NULL ORDER BY created_at,id', params
    ).fetchall():
        change = {k: row[k] for k in ('kind', 'amount_micros', 'currency', 'reason')}
        if not portal:
            change['id'] = row['id']
        changes[row['profile_id'], row['work_date_ve']].append(change)
    first = calendar_day(lo)
    dates = [(first + timedelta(days=i)).isoformat() for i in range((calendar_day(hi) - first).days + 1)]
    bounds = {day: tuple(map(datetime.fromisoformat, ve_day_utc_bounds(day, day))) for day in dates}
    # Determine eligibility before calculating winners. Removing a bonus afterwards
    # would still let an ineligible person displace the next ranked employee.
    models = {}
    excluded = set()
    for pid, person_row in people.items():
        for day in dates:
            key = pid, day
            decision = rulings.get(key, {})
            attendance = marks.get(key, {}).get('attendance')
            if attendance is None and schedules.get(key) == 'absent':
                attendance = 'absent'
            model = daily(day, person_row['country'], bindings[pid], history, rates,
                          decision.get('ruling'), [], bounds[day], as_of, attendance,
                          decision.get('custom_base_micros'))
            models[key] = model
            if model['unbind_ruling'] in ('half','full') or day > as_of or model['attendance']!='present':
                excluded.add(key)
    earned, performance, percentages = bonuses(db, team, lo, hi, people, hints, marks, excluded)
    entries = []
    for pid, p in sorted(people.items(), key=lambda pair: (pair[1]['number'] or '', pair[0])):
        cc = p['country']
        days = []
        for day in dates:
            item = models[pid, day]
            multiplier = item['holiday_multiplier']
            details = earned[pid][day]
            for hit in details:
                if hit['bonus_micros'] > 0:
                    hit['bonus_micros'] = integer(hit['bonus_micros'] * multiplier)
            item.update(bonus_detail=details, bonus_micros=signed(sum(h['bonus_micros'] for h in details)))
            mark = marks.get((pid, day), {})
            config = settings.get((item['stage_id'], cc), {})
            item.update(
                acta_halves=mark.get('acta_halves', 0),
                rank_type=mark.get('rank_type', ''),
                rank_base_micros=mark.get('rank_bonus_micros', 0),
                rank_bonus_micros=0,
                performance=performance[pid, day],
                points_hundredths=integer(config.get('points_weight_hundredths', 0) * multiplier),
                top1_micros=config.get('top1_micros', 0),
                top2_micros=config.get('top2_micros', 0),
            )
            item['rank_candidate'] = any(r['candidate'] for r in item['performance'])
            if (pid, day) in excluded:
                item.update(rank_base_micros=0, rank_type='', rank_candidate=False, bonus_detail=[],
                            bonus_micros=0, points_hundredths=0)
            else:
                item['rank_bonus_micros'] = integer(item['rank_base_micros'] * multiplier)
            item['tl_bonus_micros'] = commission(item, cc, percentages) if p['lead_id'] else 0
            item['adjustments'] = changes[pid, day]
            for kind in ('allowance', 'deduction'):
                item[kind + '_micros'] = 0
            for change in item['adjustments']:
                if change['currency'] != CURRENCY[cc]:
                    raise Conflict('Moneda incompatible / 币种不一致')
                field = change['kind'] + '_micros'
                item[field] = integer(item[field] + change['amount_micros'])
            days.append(item)
        base, bonus, allowance, deduction = (
            signed(sum(d[k + '_micros'] for d in days)) for k in ('base', 'bonus', 'allowance', 'deduction')
        )
        rank = integer(sum(d['rank_bonus_micros'] for d in days))
        balance = signed(signed(base + bonus + rank + allowance) - deduction)
        entry = dict(
            number=p['number'],
            full_name=p['full_name'],
            binance_id=p['payout_account'] or '',
            lead_name=leads.get(p['lead_id']) or '—',
            resigned=bool(p['resigned_at'] or not p['enabled']),
            country=cc,
            currency=CURRENCY[cc],
            payable_days_halves=sum(d['factor'] for d in days),
            base_total_micros=base,
            bonus_total_micros=bonus,
            rank_total_micros=rank,
            allowance_total_micros=allowance,
            deduction_total_micros=deduction,
            net_total_micros=max(0, balance),
            deduction_excess_micros=max(0, -balance),
            pending_unbind_count=sum(d['unbind_ruling'] == 'pending' for d in days),
        )
        if not portal:
            entry.update(
                profile_id=pid,
                lead_id=p['lead_id'],
                acta_halves=sum(d['acta_halves'] for d in days),
                actual_points_hundredths=sum(d['points_hundredths'] for d in days),
                tl_bonus_micros=signed(sum(d['tl_bonus_micros'] for d in days)),
            )
        else:
            # Allowlist the personal receipt. Never serialize rule or management metadata.
            entry.pop('lead_name')
            days = [
                {
                    k: d[k]
                    for k in (
                        'work_date_ve',
                        'attendance',
                        'base_micros',
                        'bonus_micros',
                        'rank_type',
                        'rank_bonus_micros',
                        'allowance_micros',
                        'deduction_micros',
                        'adjustments',
                        'unbound_today',
                        'unbind_ruling',
                        'holiday_multiplier',
                    )
                }
                for d in days
            ]
        entries.append(dict(entry=entry, items=days))
    return entries, hints
