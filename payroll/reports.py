"""Read models and literal text payroll exports."""

from io import BytesIO
from cases.rules import require, integer
from core.spreadsheet import attachment
from .calc import CURRENCY, ledger
from .rates import amount

AMOUNTS = (
    'base_total_micros',
    'bonus_total_micros',
    'allowance_total_micros',
    'deduction_total_micros',
    'net_total_micros',
)


def totals(cc):
    return dict(
        country=cc,
        currency=CURRENCY[cc],
        count=0,
        pending_unbind_count=0,
        missing_binance=0,
        **dict.fromkeys(AMOUNTS, 0),
    )


def report(db, team, period, args, export, *, include_days=False):
    country = args.get('country', '')
    lead = args.get('lead_id', '')
    pending = args.get('pending_unbind', '')
    query = args.get('q', '').strip().casefold()
    require(country in ('', 've', 'bo') and pending in ('', '0', '1', 'true', 'false'))
    groups = {}
    summary = {cc: totals(cc) for cc in CURRENCY}
    rows = []
    leaders = {}
    entries, hints = ledger(db, team, period)
    for record in entries:
        e = record['entry']
        cc = e['country']
        lid = str(e['lead_id'] or 0)
        leaders[lid] = e['lead_name']
        if (country and cc != country) or (lead and lead != lid):
            continue
        if pending in ('1', 'true') and not e['pending_unbind_count']:
            continue
        if query and not any(query in (e[k] or '').casefold() for k in ('number', 'full_name', 'binance_id')):
            continue
        if include_days:
            e['items'] = record['items']
        rows.append(e)
        group = groups.setdefault((lid, cc), dict(totals(cc), lead_id=e['lead_id'], lead_name=e['lead_name']))
        for t in (group, summary[cc]):
            t['count'] += 1
            t['missing_binance'] += int(not e['binance_id'])
            for k in (*AMOUNTS, 'pending_unbind_count'):
                t[k] = integer(t[k] + e[k])
    return dict(
        period=period,
        entries=rows,
        hints=hints,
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
                else ['number', 'full_name', 'binance_id', 'payable_days_halves', 'pending_unbind_count']
            )
            fields.extend(AMOUNTS)
            labels = ['Líder', 'País', 'Moneda'] + (
                ['Personas']
                if grouped
                else ['Código', 'Nombre', 'Binance ID', 'Días', 'Desvinculaciones pendientes']
            )
            labels += ['Base', 'Bono', 'Adicional', 'Descuento', 'Neto']
            if not grouped:
                fields.append('deduction_excess_micros')
                labels.append('Descuento excedente')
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
                    if k.endswith('_micros'):
                        val = amount(val)
                    if k == 'payable_days_halves':
                        val = f'{val//2}.{val%2*5}'
                    ws.write_string(i, j, str(val), text)
        daily = book.add_worksheet('Detalle_diario')
        daily.freeze_panes(1, 2)
        headers = [
            'Código',
            'Nombre',
            'País',
            'Moneda',
            'Fecha',
            'Cuenta',
            'Cliente',
            'Etapa',
            'Base diaria',
            'Hora de baja',
            'Decisión',
            'Base',
            'Bono',
            'Adicional',
            'Descuento',
            'Ajustes',
        ]
        daily.set_column(0, len(headers) - 1, 22, text)
        for j, h in enumerate(headers):
            daily.write_string(0, j, h, title)
        i = 0
        for e in data['entries']:
            for d in e['items']:
                i += 1
                values = [
                    e['number'],
                    e['full_name'],
                    e['country'],
                    e['currency'],
                    d['work_date_ve'],
                    d['account_username'],
                    d['client_code'],
                    d['stage_code'],
                    amount(d['rate_micros']),
                    d['unbind_time_ve'],
                    d['unbind_ruling'] if d['unbound_today'] else '',
                    amount(d['base_micros']),
                    amount(d['bonus_micros']),
                    amount(d['allowance_micros']),
                    amount(d['deduction_micros']),
                    ' | '.join(
                        ('+' if a['kind'] == 'allowance' else '-')
                        + amount(a['amount_micros'])
                        + ' '
                        + a['reason']
                        for a in d['adjustments']
                    ),
                ]
                for j, v in enumerate(values):
                    if daily.write_string(i, j, str(v or ''), text) != 0:
                        raise ValueError('Excel limits exceeded')
    return attachment(out, 'nomina_' + data['period']['period_key'] + '.xlsx')
