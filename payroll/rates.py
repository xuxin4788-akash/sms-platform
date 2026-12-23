"""Team-scoped daily base catalogs and all-or-nothing workbook input."""

from collections import defaultdict
from datetime import datetime, timedelta
import re
from uuid import uuid4
from cases import stages
from cases.rules import integer, require
from core.spreadsheet import InvalidSheet, read, workbook
from staff.attribution import payroll_bindings, payroll_people
from . import calc

HEADERS = (
    'Código cliente',
    'Cliente',
    'Código etapa',
    'Etapa',
    'Cuentas en uso',
    'País',
    'Moneda',
    'Base actual',
    'Vigente desde',
    'Nueva base diaria',
    'Fecha efectiva',
)


def amount(n):
    return ('-' if n < 0 else '') + f'{abs(n)//1000000}.{abs(n)%1000000:06}'


def save(db, team, actor, sid, cc, day, value):
    calc.calendar_day(day)
    require(cc in ('ve', 'bo'))
    db.execute(
        """INSERT INTO payroll_daily_rates
        (id,team_id,stage_id,country,currency,daily_base_micros,effective_from,updated_by,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(team_id,stage_id,country,effective_from)
        DO UPDATE SET daily_base_micros=excluded.daily_base_micros,updated_by=excluded.updated_by,
                      updated_at=excluded.updated_at""",
        (uuid4().hex, team, sid, cc, calc.CURRENCY[cc], integer(value), day, actor, datetime.utcnow()),
    )


def template(db, team):
    now = datetime.utcnow()
    today = calc.today().isoformat()
    people = payroll_people(db, team)
    by_account = {r['account_id']: r['stage_id'] for r in stages.accounts(db, team, {})}
    countries = defaultdict(set)
    for b in payroll_bindings(db, team, now, now + timedelta(microseconds=1)):
        p = people[b['profile_id']]
        if p['enabled'] and not p['resigned_at']:
            countries[by_account.get(b['account_id'])].add(p['country'])
    current = {}
    for r in db.execute(
        """SELECT * FROM payroll_daily_rates WHERE team_id=? AND effective_from<=?
                           ORDER BY effective_from""",
        (team, today),
    ).fetchall():
        current[r['stage_id'], r['country']] = (amount(r['daily_base_micros']), r['effective_from'])
    rows = []
    for (client, code), stage in stages.catalog(db, team).items():
        if not stage['account_count']:
            continue
        sid = stage['id']
        for cc in calc.CURRENCY:
            if countries[sid] and cc not in countries[sid]:
                continue
            rows.append(
                [
                    client,
                    stage['client_name'],
                    code,
                    stage['name'],
                    stage['account_count'],
                    cc.upper(),
                    calc.CURRENCY[cc],
                    *current.get((sid, cc), ('', '')),
                    '',
                    today,
                ]
            )
    return workbook(
        'bases.xlsx',
        'Bases',
        HEADERS,
        rows,
        'Paises',
        [['País', 'VE', 'BO']],
        {5: 'A'},
        [
            'Complete la nueva base y la fecha (AAAA-MM-DD). Se omiten bases vacías.',
            'Máximo 500 filas. Use punto decimal y hasta seis decimales.',
        ],
        max(501, len(rows) + 1),
    )


def import_sheet(db, team, actor, upload):
    catalog = stages.catalog(db, team)
    batch, errors, seen = [], [], set()
    for n, row, invalid in read(upload, 500, HEADERS, decimals=[HEADERS[9]], dates=[HEADERS[10]]):
        value = row[HEADERS[9]].strip()
        if not value and HEADERS[9] not in invalid:
            continue
        client, code, cc, day = (row[HEADERS[i]].strip() for i in (0, 2, 5, 10))
        cc = cc.lower()
        try:
            field = HEADERS[9]
            require(re.fullmatch(r'[0-9]{1,19}(?:\.[0-9]{1,6})?', value))
            whole, _, part = value.partition('.')
            micros = integer(int(whole) * 1000000 + int(part.ljust(6, '0')))
            field = 'Cliente / Etapa'
            sid = catalog[client, code]['id']
            field = HEADERS[5]
            require(cc in calc.CURRENCY)
            field = HEADERS[10]
            calc.calendar_day(day)
            field = 'Duplicado'
            require((sid, cc, day) not in seen)
            seen.add((sid, cc, day))
            batch.append((sid, cc, day, micros))
        except (KeyError, ValueError, OverflowError):
            errors.append(dict(row=n, field=field, error='Revise el valor / 请检查该项'))
    if errors:
        raise InvalidSheet(errors)
    for values in batch:
        save(db, team, actor, *values)
    return dict(updated=len(batch))
