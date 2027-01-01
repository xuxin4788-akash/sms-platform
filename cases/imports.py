"""Plan both preview and commit from the uploaded bytes, never from browser totals."""

from collections import defaultdict
from hashlib import sha256
from uuid import uuid4

from staff.risk import StaffError
from . import parser, rules
from .resolver import Resolver

OWNER = dict(staff_profile_id=None, account_id=None, lead_id=None)


def insert(db, table, rows):
    if not rows:
        return
    fields = list(rows[0])
    size = 900 // len(fields)
    tpl = '(' + ','.join('?' for _ in fields) + ')'
    for start in range(0, len(rows), size):
        chunk = rows[start : start + size]
        db.execute(
            f"INSERT INTO {table} ({','.join(fields)}) VALUES " + ','.join([tpl] * len(chunk)),
            tuple(row[k] for row in chunk for k in fields),
        )


def dedup(row, spec):
    fields = spec.get('repayment_dedup_fields') or (
        ['external_tx_id'] if row['external_tx_id'] else rules.COMPOSITE
    )
    rules.require(all(row[k] for k in fields))
    return sha256(rules.encode({k: row[k] for k in fields}).encode()).hexdigest()


def daily_key(row):
    return row['work_date_ve'], row['raw_agent_ref'].lower(), row['bucket'].lower()


def existing(db, team, client, kind, rows):
    assignments = defaultdict(list)
    seen = set()
    if kind == 'daily_summary':
        stages = {r['code'].lower(): r['code'] for r in db.execute(
            "SELECT code FROM case_stages WHERE team_id=? AND client_id=?", (team, client)
        ).fetchall()}
        for row in rows:
            row['bucket'] = stages.get(row['bucket'].lower(), row['bucket'])
        days = sorted({r['work_date_ve'] for r in rows})
        for i in range(0, len(days), 500):
            part = days[i:i + 500]
            marks = ','.join('?' for _ in part)
            seen.update(daily_key(r) for r in db.execute(
                f"""SELECT work_date_ve,raw_agent_ref,bucket FROM case_daily_summaries
                    WHERE team_id=? AND client_id=? AND status<>'voided' AND work_date_ve IN ({marks})""",
                (team, client, *part)).fetchall())
        return assignments, seen
    by_case = kind == 'assignment'
    keys = list({r['external_case_id'] for r in rows})
    for i in range(0, len(keys), 500):
        part = keys[i : i + 500]
        marks = ','.join('?' for _ in part)
        for item in db.execute(
            f"""SELECT id,external_case_id,assigned_date,staff_profile_id,lead_id,account_id
            FROM case_assignments WHERE team_id=? AND client_id=? AND status<>'voided'
            AND external_case_id IN ({marks}) ORDER BY assigned_date DESC""",
            (team, client, *part),
        ).fetchall():
            if by_case:
                seen.add((item['external_case_id'], item['assigned_date']))
            else:
                assignments[item['external_case_id']].append(item)
    if not by_case:
        for i in range(0, len(rows), 500):
            part = [r['dedup_key'] for r in rows[i : i + 500]]
            marks = ','.join('?' for _ in part)
            seen.update(
                r['dedup_key']
                for r in db.execute(
                    f"""SELECT dedup_key FROM case_repayments
                WHERE team_id=? AND client_id=? AND match_status<>'voided' AND dedup_key IN ({marks})""",
                    (team, client, *part),
                ).fetchall()
            )
    return assignments, seen


def issue(batch, num, code, row=None, date_only=False):
    return dict(
        id=row['id'] if row else uuid4().hex,
        team_id=batch['team_id'],
        batch_id=batch['id'],
        row_num=num,
        issue_code=code,
        external_case_id=row.get('external_case_id') if row else None,
        raw_agent_ref=row['raw_agent_ref'] if row else None,
        # Preserve payment precision for later manual resolution without a schema change.
        detail=code + ':date_only' if date_only else code,
    )


def plan(db, batch, data, spec, currency):
    team, kind = batch['team_id'], batch['kind']
    daily = kind == 'daily_summary'
    payment = kind == 'repayment'
    stream = parser.records(data, batch['filename'], spec, kind=kind)
    mapping = rules.validate('import_mapping', next(stream))
    cols = mapping['columns']
    if daily:
        rules.require('raw_agent_ref' in cols and parser.DAILY_STATS.intersection(cols))
    if payment:
        rules.require('paid_amount' in cols and ('paid_at' in cols or 'paid_date_ve' in cols))
    if payment and spec.get('repayment_dedup_fields') == ['external_tx_id']:
        rules.require('external_tx_id' in cols)
    rows, issues, preview = [], [], []
    total = 0
    preview_nums = set()
    for num, cells in stream:
        total += 1
        if total <= 20:
            preview_nums.add(num)
        try:
            row = parser.clean(cells, kind, mapping, batch['business_date'], currency)
            if payment:
                row['dedup_key'] = dedup(row, spec)
            rows.append(dict(row, row_num=num))
        except (ValueError, KeyError, OverflowError, StaffError) as exc:
            if isinstance(exc, StaffError) and exc.status == 503:
                raise
            issues.append(issue(batch, num, 'invalid_row'))
            if total <= 20:
                preview.append(dict(row_num=num, result='invalid_row'))
    rules.require(total > 0)
    resolver = Resolver(db, team)
    assignments, seen = existing(db, team, batch['client_id'], kind, rows)
    good, duplicates, amount = [], 0, 0
    errors = len(issues)
    for row in rows:
        num = row.pop('row_num')
        case = row.get('external_case_id')
        if daily:
            key = daily_key(row)
        else:
            key = row['dedup_key'] if payment else (case, row['assigned_date'])
        result = 'duplicate'
        if key in seen:
            duplicates += 1
        else:
            seen.add(key)
            date_only = row.pop('_date_only', False)
            if payment:
                at = row['paid_date_ve'] if date_only else row['paid_at_utc']
            else:
                at = row['work_date_ve'] if daily else row['assigned_date']
            owner = resolver.resolve(row['raw_agent_ref'], at, spec.get('match_extension'))
            row.update(
                id=uuid4().hex,
                batch_id=batch['id'],
                team_id=team,
                client_id=batch['client_id'],
                created_at=batch['created_at'],
            )
            if daily:
                if owner:
                    result = 'matched'
                elif resolver.known_team_ref(row['raw_agent_ref'], spec.get('match_extension')):
                    result = 'unmatched_staff'
                else:
                    result = 'external'
                row.update(status=result, updated_at=batch['created_at'])
                if result != 'external':
                    amount += row['effective_collected_amount_micros']
            elif payment:
                source = next(
                    (a for a in assignments[case] if a['assigned_date'] <= row['paid_date_ve']), None
                )
                if source and not row['raw_agent_ref'] and source['staff_profile_id'] in resolver.leads:
                    owner = {k: source[k] for k in OWNER}
                result = 'unmatched_case' if not source else 'matched' if owner else 'unmatched_staff'
                row.update(assignment_id=source['id'] if source else None, match_status=result)
                amount += row['paid_amount_micros']
            else:
                result = 'active' if owner else 'unmatched_staff'
                row.update(status='active' if owner else 'unmatched', updated_at=batch['created_at'])
                amount += (
                    row['principal_micros'] if row['total_due_micros'] is None else row['total_due_micros']
                )
            row.update(owner or OWNER)
            if result.startswith('unmatched'):
                issues.append(issue(batch, num, result, row, date_only))
            good.append(row)
        if num in preview_nums:
            sample = {
                k: row[k]
                for k in (
                    'external_case_id',
                    'assigned_date',
                    'paid_date_ve',
                    'principal_micros',
                    'total_due_micros',
                    'paid_amount_micros',
                    'currency',
                    'dpd',
                    'bucket',
                )
                if k in row
            }
            if daily:
                sample.update({k: row[k] for k in (
                    'raw_agent_ref', 'work_date_ve', 'department', 'team_group', 'assigned_count',
                    'assigned_amount_micros', 'followed_count', 'effective_collected_count',
                    'effective_collected_amount_micros', 'reported_rate_bps', 'include_extensions',
                    'collected_count', 'collected_amount_micros', 'extension_count', 'extension_amount_micros'
                )})
            preview.append(dict(sample, row_num=num, result=result))
    rules.integer(amount)
    batch.update(
        total_rows=total,
        valid_rows=len(good),
        duplicate_rows=duplicates,
        error_rows=errors,
        unmatched_rows=len(issues) - errors,
        total_amount_micros=amount,
    )
    return mapping, sorted(preview, key=lambda r: r['row_num']), good, issues
