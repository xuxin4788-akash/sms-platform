"""Read-only performance and stage simulations. Never join payments by case number."""

import csv
import io
from collections import defaultdict
from datetime import date, timezone

from core.time_utils import VE_TZ
from staff.attribution import case_staff
from . import rules, stages
from .rules import require, label


def period(args, now):
    today = now.replace(tzinfo=timezone.utc).astimezone(VE_TZ).date()
    start = today.replace(day=1)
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
        sql += ' AND is_active=1 ORDER BY client_id IS NULL, version DESC, id DESC LIMIT 1'
    row = db.execute(sql, params).fetchone()
    if not row:
        if rid:
            raise PermissionError
        return None, {}
    return {k: row[k] for k in ('id', 'name', 'version')}, rules.validate(kind, row['spec_json'], stored=True)


def select_bonus_bundle(db, team, cid, rid=None):
    """Explicit versions stand alone. Client rules win each key before team defaults."""
    if rid:
        meta, spec = select_rule(db, team, cid, 'bonus_tiers', rid)
        keys = {(e['bucket'], e['country']): meta for e in spec.get('entries', [])}
        return meta, spec, keys, [meta]

    rows = db.execute("""SELECT id,name,version,spec_json FROM case_rule_versions
        WHERE team_id=? AND (client_id=? OR client_id IS NULL) AND kind='bonus_tiers'
        AND is_active=1 ORDER BY client_id IS NULL ASC, version DESC, id DESC""", (team, cid)).fetchall()
    if not rows:
        return None, {}, {}, []
    active, entries, by_key = [], [], {}
    for row in rows:
        meta = {k: row[k] for k in ('id', 'name', 'version')}
        spec = rules.validate('bonus_tiers', row['spec_json'], stored=True)
        if spec.get('mode') != 'interval':
            if not active:
                return meta, spec, {}, [meta]
            continue
        active.append(meta)
        for entry in spec['entries']:
            key = entry['bucket'], entry['country']
            if key not in by_key:
                entries.append(entry)
                by_key[key] = meta
    return active[0], dict(mode='interval', entries=entries), by_key, active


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


def count_rate(row):
    return row['collected_count'] * 10000 // row['assigned_count'] if row['assigned_count'] else 0


def performance(db, team, cid, args, now):
    country = args.get('country', '')
    require(country in ('', 've', 'bo'))
    countries = defaultdict(set)
    lo, hi = period(args, now)
    source = args.get('stage_source', 'account_stage')
    require(source in ('account_stage', 'case_bucket'))
    match = stages.matcher(db, team, lo, hi, client_id=cid) if source == 'account_stage' else None
    group = args.get('group_by', 'staff')
    require(group in ('staff', 'lead'))
    rule, spec, rule_by_key, active_rules = select_bonus_bundle(db, team, cid, args.get('rule_version_id'))
    staff, leads = case_staff(db, team), lead_names(db, team)
    groups = defaultdict(lambda: defaultdict(totals))
    summary = dict(unmatched_count=0, unmatched_amount_micros=0, **totals())
    rows = performance_rows(db, team, cid, lo, hi)
    for row in iter(rows.fetchone, None):
        bucket = performance_stage(row, match)
        if args.get('bucket') and args['bucket'] != bucket:
            continue
        pid = row['staff_profile_id']
        origin = (staff.get(pid, {}).get('country') or '').lower() or None
        if country and origin != country:
            continue
        key = pid if group == 'staff' else row['lead_id']
        if row['state'] not in ('active', 'matched') or not pid or key is None:
            # A summary produces two metrics but only one unresolved source row.
            if not row['daily'] or row['metric'] == 'collected':
                summary['unmatched_count'] += 1
            summary['unmatched_amount_micros'] += row['amount']
            continue
        countries[key, bucket].add(origin)
        part = groups[key][bucket]
        part[row['metric'] + '_count'] += row['count']
        part[row['metric'] + '_amount_micros'] += row['amount']
    interval = spec.get('mode') == 'interval'
    currencies = set()
    if interval:
        summary.update(bonus_usdt_micros=0, bonus_bob_micros=0)
    items = []
    for key in sorted(groups):
        origins = set().union(*(countries[key, b] for b in groups[key]))
        origin = next(iter(origins)) if len(origins) == 1 else None
        currency = rules.BONUS_CURRENCY.get(origin) if interval else None
        item = totals()
        buckets = []
        for bucket, part in sorted(groups[key].items()):
            bps = rate(part)
            # A mixed-country lead has no single applicable national schedule.
            if interval and currency and bucket:
                part['bonus_micros'] = rules.simulate(
                    spec,
                    dict(
                        bucket=bucket,
                        country=origin,
                        collected_amount_micros=part['collected_amount_micros'],
                        recovery_rate_bps=bps,
                        collected_count=part['collected_count'],
                        count_recovery_rate_bps=count_rate(part),
                    ),
                )
            elif bucket in spec.get('buckets', {}):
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
                if not interval or field != 'bonus_micros':
                    summary[field] += value
            if interval:
                part['bonus_currency'] = currency
                part['rule_id'] = rule_by_key.get((bucket, origin), {}).get('id')
            buckets.append(
                dict(
                    bucket=bucket,
                    staff_country=(
                        next(iter(countries[key, bucket])) if len(countries[key, bucket]) == 1 else None
                    ),
                    count_recovery_rate_bps=count_rate(part),
                    recovery_rate_bps=bps,
                    **part
                )
            )
        if group == 'staff':
            person = staff.get(key, {})
            item.update(
                staff_profile_id=key, staff_name=person.get('full_name'), staff_number=person.get('number')
            )
        else:
            item.update(lead_id=key, lead_name=leads.get(key))
        if interval:
            item['bonus_currency'] = currency
            currencies.update(rules.BONUS_CURRENCY[c] for c in origins if c in rules.BONUS_CURRENCY)
            if currency:
                summary[f'bonus_{currency.lower()}_micros'] += item['bonus_micros']
        item.update(
            staff_country=origin,
            count_recovery_rate_bps=count_rate(item),
        )
        items.append(dict(**item, buckets=buckets, recovery_rate_bps=rate(item)))
    if interval:
        if country:
            currencies.add(rules.BONUS_CURRENCY[country])
        currency = next(iter(currencies)) if len(currencies) == 1 else None
        summary['bonus_currency'] = currency
        if currency:
            summary['bonus_micros'] = summary[f'bonus_{currency.lower()}_micros']
    summary['count_recovery_rate_bps'] = count_rate(summary)
    summary['recovery_rate_bps'] = rate(summary)
    return dict(
        rule=rule, active_rules=active_rules, stage_source=source, group_by=group,
        date_from=lo, date_to=hi, items=items, summary=summary
    )


def csv_export(report):
    buf = io.StringIO(newline='')
    cols = [
        'staff_profile_id',
        'staff_number',
        'staff_name',
        'lead_id',
        'lead_name',
        *totals(),
        'bonus_currency',
        'recovery_rate_bps',
        'staff_country',
        'count_recovery_rate_bps',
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


def performance_rows(db, team, cid, lo, hi):
    params = (team, cid, lo, hi)
    sql = """SELECT staff_profile_id,lead_id,bucket,status AS state,account_id,assigned_date AS day,
        coalesce(total_due_micros,principal_micros,0) AS amount,'assigned' AS metric,1 AS count,FALSE AS daily
        FROM case_assignments WHERE team_id=? AND client_id=? AND assigned_date BETWEEN ? AND ? AND status<>'voided'
        UNION ALL SELECT r.staff_profile_id,r.lead_id,a.bucket,r.match_status,
        CASE WHEN r.account_id IS NULL AND r.staff_profile_id IS NOT NULL
             AND r.staff_profile_id=a.staff_profile_id THEN a.account_id ELSE r.account_id END,
        r.paid_date_ve,r.paid_amount_micros,'collected',1,FALSE
        FROM case_repayments r LEFT JOIN case_assignments a ON a.team_id=r.team_id AND a.client_id=r.client_id
        AND a.id=r.assignment_id WHERE r.team_id=? AND r.client_id=? AND r.paid_date_ve BETWEEN ? AND ?
        AND r.match_status<>'voided'"""
    if not has_daily(db):
        return db.execute(sql, params * 2)
    sql += """
        UNION ALL SELECT staff_profile_id,lead_id,bucket,status,account_id,work_date_ve,
        assigned_amount_micros,'assigned',assigned_count,TRUE FROM case_daily_summaries
        WHERE team_id=? AND client_id=? AND work_date_ve BETWEEN ? AND ?
          AND status IN ('matched','unmatched_staff')
        UNION ALL SELECT staff_profile_id,lead_id,bucket,status,account_id,work_date_ve,
        effective_collected_amount_micros,'collected',effective_collected_count,TRUE FROM case_daily_summaries
        WHERE team_id=? AND client_id=? AND work_date_ve BETWEEN ? AND ?
          AND status IN ('matched','unmatched_staff')"""
    return db.execute(sql, params * 4)


def has_daily(db):
    # Payroll also supports cases v2–4.
    return db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='cases'").fetchone()['v'] == 5


def performance_stage(row, match):
    if not match:
        return row['bucket'] or ''
    stage = match(row['account_id'], row['day'], row['staff_profile_id'])
    # Detail rows carry a case aging band, not the daily report's stage.
    if row['daily'] and (not stage or stage == stages.UNASSIGNED) and row['bucket']:
        return row['bucket']
    return stage or stages.UNASSIGNED


def external_benchmarks(db, team, cid, lo, hi):
    """The live key gives one row per external agent/day/bucket. Never expose their identities."""
    groups = defaultdict(list)
    if not has_daily(db):
        return groups
    rows = db.execute("""SELECT work_date_ve,bucket,assigned_count,assigned_amount_micros,
        effective_collected_count AS collected_count,effective_collected_amount_micros AS collected_amount_micros
        FROM case_daily_summaries WHERE team_id=? AND client_id=? AND work_date_ve BETWEEN ? AND ?
        AND status='external'""", (team, cid, lo, hi))
    for row in iter(rows.fetchone, None):
        groups[row['work_date_ve'], row['bucket']].append(dict(
            collected_amount_micros=row['collected_amount_micros'], collected_count=row['collected_count'],
            recovery_rate_bps=rate(row), count_recovery_rate_bps=count_rate(row)))
    return groups
