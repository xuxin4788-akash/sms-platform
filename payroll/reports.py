"""Read models and literal text payroll exports."""

from io import BytesIO
from cases.rules import require, signed
from core.spreadsheet import attachment
from staff.directory import leaders as active_leaders
from . import calc
from .calc import CURRENCY, ledger
from .rates import amount

AMOUNTS = (
    'base_total_micros',
    'bonus_total_micros',
    'rank_total_micros',
    'allowance_total_micros',
    'deduction_total_micros',
    'net_total_micros',
)


def displayed_rate(row):
    by_count = row['metric'] == 'count_recovery_rate' or (
        not row['assigned_amount_micros'] and row['assigned_count'] > 0)
    value = row['count_recovery_rate_bps'] if by_count else row['recovery_rate_bps']
    return f"{value//100}.{value%100:02}%"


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
    as_of = calc.today().isoformat()
    entries, hints = ledger(db, team, period, as_of=as_of)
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
                t[k] = signed(t[k] + e[k])
        for k in ('actual_points_hundredths', 'tl_bonus_micros', 'acta_halves'):
            group[k] = signed(group.get(k, 0) + e[k])
    configs, marks = calc.lead_inputs(db, team, period)
    if not query and pending not in ('1', 'true'):
        active = {r['id']: r['username'] for r in active_leaders(db, team)}
        for uid, cc in configs:
            lid = str(uid)
            if uid not in active or (country and cc != country) or (lead and lead != lid):
                continue
            name = leaders.setdefault(lid, active[uid])
            groups.setdefault(
                (lid, cc),
                dict(
                    totals(cc),
                    lead_id=uid,
                    lead_name=name,
                    actual_points_hundredths=0,
                    tl_bonus_micros=0,
                    acta_halves=0,
                ),
            )
    for group in groups.values():
        config = configs.get((group['lead_id'], group['country']))
        group.update(calc.lead_pay(period, group, config, marks, as_of))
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
            labels += ['Base', 'Bono', 'Bono Rank', 'Adicional', 'Descuento', 'Neto']
            if not grouped:
                fields.append('deduction_excess_micros')
                labels.append('Descuento excedente')
            fields.append('acta_halves')
            labels.append('ACTA')
            if grouped:
                fields.extend(
                    [
                        'pay_mode', 'lead_worked_days_halves',
                        'actual_points_hundredths',
                        'period_points_target_hundredths',
                        'points_salary_micros',
                        'tl_bonus_micros',
                        'lead_total_micros',
                        'missing_config',
                    ]
                )
                labels.extend(
                    [
                        'Modo de pago', 'Asistencia del líder',
                        'Puntos',
                        'Meta del período',
                        'Base del líder',
                        'Bono TL',
                        'Total líder',
                        'Configuración',
                    ]
                )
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
                    if k.endswith('_hundredths'):
                        val = f'{val//100}.{val%100:02}'
                    if k == 'missing_config':
                        val = 'Sin configurar' if val else 'OK'
                    if k.endswith('_halves'):
                        val = f'{val//2}.{val%2*5}'
                    if k == 'pay_mode':
                        val = {'points': 'Puntos', 'protected': 'Protección'}.get(val, '—')
                    if k == 'lead_worked_days_halves':
                        val = f"{val} / {row['period_base_days']}" if row['pay_mode'] == 'protected' else '—'
                    if k == 'period_points_target_hundredths' and row['pay_mode'] != 'points':
                        val = '—'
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
            'Asistencia',
            'Asignaciones',
            'Pagos',
            'Recuperación (%)',
            'Cobrado',
            'Posición',
            'Bono Rank',
            'Bono TL',
            'ACTA',
        ]
        daily.set_column(0, len(headers) - 1, 22, text)
        for j, h in enumerate(headers):
            daily.write_string(0, j, h, title)
        i = 0
        for e in data['entries']:
            for d in e['items']:
                i += 1
                parts = d['performance']

                def detail(fn):
                    return ' | '.join(f"{p['client_code']} · {p['stage']} {fn(p)}" for p in parts) or '0'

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
                    d['attendance'],
                    detail(lambda r: r['assigned_count']),
                    detail(lambda r: r['collected_count']),
                    detail(displayed_rate),
                    detail(lambda r: amount(r['collected_amount_micros']) + ' ' + r['client_currency']),
                    d['rank_type'],
                    amount(d['rank_bonus_micros']),
                    amount(d['tl_bonus_micros']),
                    str(d['acta_halves'] / 2),
                ]
                for j, v in enumerate(values):
                    if daily.write_string(i, j, str(v or ''), text) != 0:
                        raise ValueError('Excel limits exceeded')
    return attachment(out, 'nomina_' + data['period']['period_key'] + '.xlsx')
