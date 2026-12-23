"""Read models and literal text payroll exports."""

from io import BytesIO
import json
from cases.analytics import lead_names
from cases.rules import require
from core.spreadsheet import attachment
from staff.attribution import payroll_people
from .calc import CURRENCY

AMOUNTS = (
    'base_total_micros',
    'bonus_total_micros',
    'allowance_micros',
    'deduction_micros',
    'net_total_micros',
)


def entries(db, team, *, period=None, eid=None, person=None):
    clauses = ['e.team_id=?']
    args = [team]
    for key, value in [('period_id', period), ('id', eid)]:
        if value is not None:
            clauses.append('e.' + key + '=?')
            args.append(value)
    if person:
        clauses.extend(["e.status IN ('verified','paid')", "e.profile_id=?"])
        args.append(person['id'])
    people = {person['id']: person} if person else payroll_people(db, team)
    leads = lead_names(db, team)
    rows = db.execute(
        """SELECT e.*,p.period_key,p.date_from,p.date_to,p.cycle_type FROM payroll_entries e
        JOIN payroll_periods p ON p.id=e.period_id AND p.team_id=e.team_id WHERE """
        + ' AND '.join(clauses)
        + ' ORDER BY p.date_to DESC,e.country,e.profile_id',
        tuple(args),
    ).fetchall()
    result = []
    for row in rows:
        e = dict(row)
        p = people.get(e['profile_id'])
        if not p:
            continue
        e.update(
            number=p['number'],
            full_name=p['full_name'],
            binance_id=p['payout_account'] or '',
            resigned=bool(p['resigned_at'] or not p['enabled']),
            lead_name=leads.get(e['lead_id']) or '—',
        )
        if person:
            for name in ('note', 'verified_by', 'paid_by', 'team_id', 'profile_id', 'lead_id'):
                e.pop(name)
        result.append(e)
    return result


def detail(db, team, eid, person=None):
    found = entries(db, team, eid=eid, person=person)
    if not found:
        raise LookupError
    items = []
    for row in db.execute(
        """SELECT d.* FROM payroll_daily_items d JOIN payroll_entries e
           ON e.team_id=d.team_id AND e.id=d.entry_id AND e.profile_id=d.profile_id AND e.period_id=d.period_id
           WHERE e.team_id=? AND e.id=? AND e.status=? AND e.updated_at=?
           ORDER BY d.work_date_ve""",
        (team, eid, found[0]['status'], found[0]['updated_at']),
    ).fetchall():
        d = dict(row)
        d['bonus_detail'] = json.loads(d.pop('bonus_detail_json'))
        if person:
            for name in ('ruled_by', 'team_id', 'profile_id', 'id', 'entry_id', 'period_id'):
                d.pop(name)
        items.append(d)
    if not items:  # Reopened or recalculated between reads. Never return a new draft to the portal.
        raise LookupError
    return dict(entry=found[0], items=items)


def totals(cc):
    return dict(
        country=cc,
        currency=CURRENCY[cc],
        count=0,
        verified=0,
        paid=0,
        pending_unbind_count=0,
        missing_fx=0,
        missing_binance=0,
        **dict.fromkeys(AMOUNTS, 0),
    )


def report(db, period, args, export):
    country = args.get('country', '')
    status = args.get('status', '')
    lead = args.get('lead_id', '')
    pending = args.get('pending_unbind', '')
    query = args.get('q', '').strip().casefold()
    require(
        country in ('', 've', 'bo')
        and status in ('', 'verified', 'paid', 'draft')
        and pending in ('', '0', '1', 'true', 'false')
    )
    groups = {}
    summary = {cc: totals(cc) for cc in CURRENCY}
    rows = []
    leaders = {}
    for e in entries(db, period['team_id'], period=period['id']):
        cc = e['country']
        lid = str(e['lead_id'] or 0)
        leaders[lid] = e['lead_name']
        if (country and cc != country) or (status and e['status'] != status) or (lead and lead != lid):
            continue
        if pending in ('1', 'true') and not e['pending_unbind_count']:
            continue
        if query and not any(query in (e[k] or '').casefold() for k in ('number', 'full_name', 'binance_id')):
            continue
        rows.append(e)
        group = groups.setdefault((lid, cc), dict(totals(cc), lead_id=e['lead_id'], lead_name=e['lead_name']))
        for t in (group, summary[cc]):
            t['count'] += 1
            t['verified'] += int(e['status'] == 'verified')
            t['paid'] += int(e['status'] == 'paid')
            t['missing_binance'] += int(not e['binance_id'])
            for k in (*AMOUNTS, 'pending_unbind_count', 'missing_fx'):
                t[k] += e[k]
    return dict(
        period=period,
        entries=rows,
        leaders=leaders,
        groups=list(groups.values()),
        can_export=export,
        summary=dict(ve_usdt=summary['ve'], bo_bob=summary['bo']),
    )


def sheet(data):
    from xlsxwriter import Workbook

    out = BytesIO()
    with Workbook(out, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False}) as book:
        text = book.add_format({'num_format': '@'})
        title = book.add_format({'bold': True, 'bg_color': '#DDEEFF'})
        for tab in ('VE_USDT', 'BO_BOB', 'Resumen_Lideres'):
            grouped = tab == 'Resumen_Lideres'
            ws = book.add_worksheet(tab)
            ws.freeze_panes(1, 1)
            fields = ['lead_name', 'country', 'currency'] + (
                ['count']
                if grouped
                else ['number', 'full_name', 'binance_id', 'payable_days_halves', 'status']
            )
            fields.extend(AMOUNTS)
            labels = ['Líder', 'País', 'Moneda'] + (
                ['Personas'] if grouped else ['Código', 'Nombre', 'Binance ID', 'Días', 'Estado']
            )
            labels += ['Base', 'Bono', 'Adicional', 'Descuento', 'Neto']
            for j, h in enumerate(labels):
                ws.write_string(0, j, h, title)
            ws.set_column(0, len(fields) - 1, 22, text)
            i = 0
            for row in data['groups' if grouped else 'entries']:
                if not grouped and row['currency'] != tab.split('_')[1]:
                    continue
                i += 1
                for j, k in enumerate(fields):
                    val = row[k]
                    if k in AMOUNTS:
                        val = f'{val//1000000}.{val%1000000:06}'
                    if k == 'payable_days_halves':
                        val = f'{val//2}.{val%2*5}'
                    ws.write_string(i, j, str(val or ''), text)
    return attachment(out, 'nomina_' + data['period']['period_key'] + '.xlsx')
