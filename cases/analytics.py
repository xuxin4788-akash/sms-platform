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


def overrides(db, team, cid, lo, hi, inactive=False):
    sql = """SELECT o.*, c.code AS client_code,c.name AS client_name FROM case_bonus_day_overrides o
        JOIN case_clients c ON o.team_id=c.team_id AND o.client_id=c.id
        WHERE o.team_id=? AND o.work_date_ve BETWEEN ? AND ?"""
    params = [team, lo, hi]
    if cid:
        sql += ' AND o.client_id=?'
        params.append(cid)
    if not inactive:
        sql += ' AND o.is_active=TRUE'
    return [dict(r) for r in db.execute(sql+' ORDER BY o.work_date_ve DESC,o.created_at DESC', params).fetchall()]


class BonusResolver:
    """Load once per client. Resolve keys independently, in client then team order."""

    def __init__(self, db, team, cid, lo, hi, rid=None):
        version = db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='cases'").fetchone()['v']
        self.overrides = overrides(db, team, cid, lo, hi) if version >= 6 else []
        self.cuts = {(r['work_date_ve'], r['bucket'].lower()): r['reduction_bps'] for r in self.overrides}
        start = 'effective_from' if version >= 6 else "'2000-01-01'"
        sql = f"""SELECT id,name,version,spec_json,{start} AS effective_from FROM case_rule_versions
            WHERE team_id=? AND (client_id=? OR client_id IS NULL) AND kind='bonus_tiers'"""
        params = [team, cid]
        if rid:
            sql += ' AND id=?'
            params.append(label(rid))
        else:
            sql += ' AND is_active=TRUE'
            if version >= 3:
                sql += ' AND archived_at IS NULL'
            sql += ' ORDER BY client_id IS NULL ASC,effective_from DESC,version DESC,id DESC'
        self.rows = []
        self.active = []
        self.keys = set()
        self.fixed = bool(rid)
        for r in db.execute(sql, params).fetchall():
            meta = {k: r[k] for k in ('id', 'name', 'version', 'effective_from')}
            if not rid and meta['effective_from'] > hi:
                continue
            spec = rules.validate('bonus_tiers', r['spec_json'], stored=True)
            entries = {(e['bucket'], e['country']): e for e in spec.get('entries', [])}
            self.keys.update(entries)
            self.rows.append((meta, entries, spec.get('buckets'), spec.get('metric')))
            self.active.append(meta)
        if rid and not self.rows:
            raise PermissionError

    def resolve(self, day, bucket, cc, special=True):
        cut = self.cuts.get((day, bucket.lower()), self.cuts.get((day, ''), 0)) if special else 0
        classic = None
        for meta, entries, legacy, metric in self.rows:
            if not self.fixed and meta['effective_from'] > day:
                continue
            if classic is None:
                classic = bool(legacy)
            if legacy and not classic:
                continue
            if classic and bucket not in legacy:
                break
            entry = entries.get((bucket, cc))
            if legacy and bucket in legacy:
                entry = dict(legacy=True, bucket=bucket, country=cc,
                             metric='amount_recovery_rate' if metric == 'recovery_rate' else metric,
                             tiers=[dict(t, min_op='>=', max_op='<=', bonus_micros=t['flat_bonus_micros'])
                                    for t in legacy[bucket]])
            if entry:
                return meta, entry, rules.apply_target_reduction(entry, cut), cut
        return {}, {}, {}, cut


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


def source_rows(db, team, cid, lo, hi):
    # Project only attribution, batch and metric fields. Never fetch borrower identifiers.
    sql = """WITH src AS (
      SELECT staff_profile_id,lead_id,bucket,status AS state,account_id,assigned_date AS day,
        batch_id,raw_agent_ref,currency,'assignment' AS source_kind,1 AS assigned_count,
        coalesce(total_due_micros,principal_micros,0) AS assigned_amount_micros,0 AS followed_count,
        0 AS collected_count,0 AS collected_amount_micros,0 AS extension_count,0 AS extension_amount_micros,
        FALSE AS include_extensions,NULL AS reported_rate_bps,0 AS effective_collected_count,
        0 AS effective_collected_amount_micros
      FROM case_assignments WHERE team_id=? AND client_id=? AND assigned_date BETWEEN ? AND ? AND status<>'voided'
      UNION ALL SELECT r.staff_profile_id,r.lead_id,a.bucket,r.match_status,
        CASE WHEN r.account_id IS NULL AND r.staff_profile_id=a.staff_profile_id THEN a.account_id ELSE r.account_id END,
        r.paid_date_ve,r.batch_id,r.raw_agent_ref,r.currency,'repayment',0,0,0,1,r.paid_amount_micros,
        0,0,FALSE,CAST(NULL AS INTEGER),1,r.paid_amount_micros
      FROM case_repayments r LEFT JOIN case_assignments a ON a.team_id=r.team_id AND a.client_id=r.client_id
        AND a.id=r.assignment_id WHERE r.team_id=? AND r.client_id=? AND r.paid_date_ve BETWEEN ? AND ?
        AND r.match_status<>'voided'
      UNION ALL SELECT staff_profile_id,lead_id,bucket,status,account_id,work_date_ve,batch_id,raw_agent_ref,
        currency,'daily_summary',assigned_count,assigned_amount_micros,followed_count,collected_count,
        collected_amount_micros,extension_count,extension_amount_micros,include_extensions,reported_rate_bps,
        effective_collected_count,effective_collected_amount_micros
      FROM case_daily_summaries WHERE team_id=? AND client_id=? AND work_date_ve BETWEEN ? AND ?
        AND status IN ('matched','unmatched_staff'))
      SELECT src.*,b.filename AS batch_filename,u.username AS account_username
      FROM src JOIN case_import_batches b ON b.id=src.batch_id AND b.team_id=? AND b.client_id=?
      LEFT JOIN users u ON u.id=src.account_id AND u.team_creator_id=b.team_id ORDER BY day,batch_id,raw_agent_ref"""
    rows = db.execute(sql, (team, cid, lo, hi)*3 + (team, cid))
    for r in iter(rows.fetchone, None):
        yield dict(r, daily=r['source_kind'] == 'daily_summary')


MEASURES = ('assigned_count', 'assigned_amount_micros', 'followed_count', 'collected_count',
            'collected_amount_micros', 'extension_count', 'extension_amount_micros',
            'effective_collected_count', 'effective_collected_amount_micros')


def price(row, resolver, day, cc, special):
    bucket = row['bucket']
    meta, _, entry, cut = resolver.resolve(day, bucket, cc, special)
    row.update(recovery_rate_bps=rate(row), count_recovery_rate_bps=count_rate(row),
               rule_id=meta.get('id'), rule_name=meta.get('name'), rule_version=meta.get('version'),
               effective_from=meta.get('effective_from'), reduction_bps=cut,
               metric=entry.get('metric'), tier_label='', bonus_micros=0)
    if not entry:
        return
    value = row[rules.METRICS[entry['metric']]]
    if entry.get('legacy') and entry['metric'] == 'amount_recovery_rate':
        value = min(10000, value)
    tier = rules.match_tier(entry, value)
    if tier:
        def bound(side):
            v = tier[side]
            if entry['metric'].endswith('_rate'):
                return f'{v//100}.{v%100:02d}%'
            if entry['metric'] == 'collected_amount':
                return f'{v//1000000}.{v%1000000:06d}'.rstrip('0').rstrip('.')
            return str(v)

        row['tier_label'] = ' '.join(tier[k+'_op'] + bound(k) for k in ('min','max') if tier[k] is not None)
        row['bonus_micros'] = tier['bonus_micros'] + row['collected_amount_micros'] * tier.get('rate_bps', 0) // 10000


def performance(db, team, cid, args, now, details=False):
    lo, hi = period(args, now)
    country, group = args.get('country', ''), args.get('group_by', 'staff')
    source = args.get('stage_source', 'account_stage')
    require(country in ('', 've', 'bo') and group in ('staff', 'lead'))
    require(source in ('account_stage', 'case_bucket'))
    q, lead = args.get('q', '').strip().casefold(), args.get('lead_id')
    require(len(q) <= 120 and (lead is None or lead.isascii() and lead.isdigit() and int(lead) > 0))
    match = stages.matcher(db, team, lo, hi, client_id=cid) if source == 'account_stage' else None
    resolver = BonusResolver(db, team, cid, lo, hi, args.get('rule_version_id'))
    staff, leads = case_staff(db, team), lead_names(db, team)
    if args.get('staff_profile_id') and args['staff_profile_id'] not in staff:
        raise PermissionError
    groups, sources, combined = defaultdict(lambda: defaultdict(dict)), [], {}
    origins, managers = defaultdict(set), defaultdict(set)
    summary = dict(unmatched_count=0, unmatched_amount_micros=0, daily_bonus_micros=0, **totals())
    for r in source_rows(db, team, cid, lo, hi):
        bucket = performance_stage(r, match)
        if args.get('bucket') and bucket != args['bucket']:
            continue
        if details and bucket != args.get('detail_bucket', bucket):
            continue
        pid, lid, day = r['staff_profile_id'], r['lead_id'], r['day']
        if (lead and lid != int(lead)) or (args.get('staff_profile_id') and pid != args['staff_profile_id']):
            continue
        person = staff.get(pid, {})
        cc = (person.get('country') or '').lower() or None
        account = r['account_username'] or r['raw_agent_ref'] or ''
        name, number = person.get('full_name'), person.get('number')
        if country and cc != country or q and not any(q in (x or '').casefold() for x in
                (name, number, leads.get(lid), account, r['raw_agent_ref'])):
            continue
        key = pid if group == 'staff' else lid
        if r['state'] not in ('active', 'matched') or not pid or key is None:
            summary['unmatched_count'] += 1
            summary['unmatched_amount_micros'] += r['assigned_amount_micros'] + r['effective_collected_amount_micros']
            continue
        origins[key].add(cc)
        if lid is not None:
            managers[key].add(lid)
        days = groups[key][bucket]
        if day not in days:
            days[day] = dict.fromkeys(MEASURES, 0)
            days[day].update(bucket=bucket, work_date_ve=day, accounts=set())
        part = days[day]
        if account:
            part['accounts'].add(account)
        for field in MEASURES:
            part[field] += r[field]
        if details:
            r.update(key=key, work_date_ve=day, raw_bucket=r['bucket'] or '', bucket=bucket,
                     account_username=account, staff_name=name, staff_number=number, lead_name=leads.get(lid),
                     staff_country=cc)
            identity = (key, day, bucket, account, r['raw_bucket'], r['batch_id'], r['source_kind'], cc, lid)
            if not r['daily'] and identity in combined:
                for field in MEASURES:
                    combined[identity][field] += r[field]
            else:
                combined[identity] = r
                sources.append(r)
    interval = bool(resolver.keys) and (not resolver.rows[0][2] or any(
        not legacy and meta['effective_from'] >= lo for meta, _, legacy, _ in resolver.rows))
    currencies, items, daily = set(), [], []
    bonuses = ('bonus_micros', 'daily_bonus_micros')
    if interval:
        for f in bonuses:
            for code in ('usdt', 'bob'):
                summary[f.replace('_micros', f'_{code}_micros')] = 0
    for key in sorted(groups):
        cc = next(iter(origins[key])) if len(origins[key]) == 1 else None
        currency = rules.BONUS_CURRENCY.get(cc) if interval else None
        currencies.update(rules.BONUS_CURRENCY[c] for c in origins[key] if c in rules.BONUS_CURRENCY)
        ids = sorted(managers[key])
        info = dict(key=key, lead_ids=ids, lead_id=ids[0] if len(ids)==1 else None,
                    lead_name=' / '.join(leads[i] for i in ids if i in leads),
                    staff_country=cc, bonus_currency=currency)
        if group == 'staff':
            person = staff.get(key, {})
            info.update(staff_profile_id=key, staff_name=person.get('full_name'), staff_number=person.get('number'))
        buckets = []
        for bucket, days in sorted(groups[key].items()):
            for day, row in days.items():
                row.update(info, accounts=sorted(row['accounts']))
                # Price effective collections, retaining originals alongside them for the audit.
                original_count, original_amount = row['collected_count'], row['collected_amount_micros']
                row.update(collected_count=row['effective_collected_count'],
                           collected_amount_micros=row['effective_collected_amount_micros'])
                price(row, resolver, day, cc, True)
                row.update(collected_count=original_count, collected_amount_micros=original_amount)
                if details:
                    daily.append(row)
            part = {f: sum(x[f] for x in days.values()) for f in MEASURES}
            part.update(bucket=bucket, staff_country=cc, bonus_currency=currency,
                        collected_count=part['effective_collected_count'],
                        collected_amount_micros=part['effective_collected_amount_micros'],
                        accounts=sorted({a for x in days.values() for a in x['accounts']}),
                        daily_bonus_micros=sum(x['bonus_micros'] for x in days.values()),
                        special_day_count=sum(bool(x['reduction_bps']) for x in days.values()))
            price(part, resolver, hi, cc, lo == hi)
            buckets.append(part)
        item = {f: sum(b[f] for b in buckets) for f in (*totals(), 'daily_bonus_micros')}
        item.update(info, accounts=sorted({a for b in buckets for a in b['accounts']}), buckets=buckets,
                    recovery_rate_bps=rate(item), count_recovery_rate_bps=count_rate(item))
        items.append(item)
        for field in (*totals(), 'daily_bonus_micros'):
            if interval and field in bonuses:
                if currency:
                    summary[field.replace('_micros', '_'+currency.lower()+'_micros')] += item[field]
            else:
                summary[field] += item[field]
    if interval:
        if country:
            currencies.add(rules.BONUS_CURRENCY[country])
        currency = next(iter(currencies)) if len(currencies)==1 else None
        summary['bonus_currency'] = currency
        if currency:
            for f in bonuses:
                summary[f] = summary[f.replace('_micros', '_'+currency.lower()+'_micros')]
    summary.update(recovery_rate_bps=rate(summary), count_recovery_rate_bps=count_rate(summary))
    result = dict(rule=resolver.active[0] if resolver.active else None, active_rules=resolver.active,
                  stage_source=source, group_by=group, date_from=lo, date_to=hi, items=items, summary=summary,
                  leads=[dict(id=i, name=n) for i,n in sorted(leads.items())], applied_overrides=resolver.overrides)
    if details:
        client = db.execute('SELECT code,name,currency FROM case_clients WHERE team_id=? AND id=?', (team,cid)).fetchone()
        daily.sort(key=lambda x: (x['work_date_ve'], x.get('staff_number') or x['key'], x['bucket']))
        result.update(resolver=resolver, client=dict(client), sources=sources, daily=daily)
    return result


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
        'buckets', 'accounts', 'daily_bonus_micros',
    ]
    writer = csv.writer(buf)
    writer.writerow(cols)
    for row in report['items']:

        def cell(key):
            v = row.get(key)
            if key == 'accounts':
                v = ' / '.join(v)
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
    return db.execute("SELECT max(version) AS v FROM module_migrations WHERE module='cases'").fetchone()['v'] >= 5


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
