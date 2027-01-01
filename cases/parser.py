"""Bounded streams. No raw spreadsheet cells in exceptions returned to clients."""

import csv
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO, StringIO
from itertools import islice
import re
import unicodedata
from zipfile import ZipFile

from core.time_utils import VE_TZ
from staff.risk import fingerprint
from .rules import DATES, MAX, label, require

LIMIT = 10 * 1024**2
SERIAL = re.compile(r'[0-9]{1,7}(?:\.[0-9]{1,14})?')
COMMON = {'external_case_id', 'raw_agent_ref', 'currency'}
DAILY_STATS = {'assigned_count', 'collected_count', 'collected_amount'}
KIND_FIELDS = {
    'daily_summary': DAILY_STATS | {'raw_agent_ref', 'currency', 'work_date_ve', 'department',
                                   'team_group', 'bucket', 'assigned_amount', 'followed_count',
                                   'extension_count', 'extension_amount', 'reported_rate'},
    'assignment': COMMON | {'debtor_name', 'phone', 'identity', 'dpd', 'bucket', 'principal',
                            'total_due', 'assigned_date', 'due_date'},
    'repayment': COMMON | {'external_tx_id', 'paid_amount', 'paid_at', 'paid_date_ve'},
}
ALIASES = {
    'reported_rate': '催回率|回收率|recuperacion|recovery rate|rate',
    'extension_amount': '当日展期金额|展期金额|monto prorroga|extension amount',
    'extension_count': '当日展期笔数|展期笔数|展期单数|prorrogas|extension count',
    'collected_amount': '当日催回金额|催回金额|回款金额|已回款金额|monto cobrado|collected amount',
    'collected_count': '当日催回订单数|催回订单数|回款笔数|催回笔数|pagos|collected count',
    'followed_count': '跟进单数|跟进数|seguimiento',
    'assigned_amount': '有效金额|分案金额|分案总额|monto asignado',
    'assigned_count': '有效单数|分案单数|分案数|asignados|assigned count',
    'team_group': '小组|grupo|group',
    'department': '部门|departamento|dept',
    'work_date_ve': '日期|业务日期|fecha|date',
    'external_case_id': 'case id|case|loan id|contrato|id caso|caso|credito|expediente|案件编号|案件号|合同号',
    'debtor_name': 'name|debtor|nombre|cliente|deudor|姓名|债务人',
    'phone': 'telefono|celular|mobile|手机号|电话',
    'identity': 'cedula|documento|dni|身份证号|证件号',
    'dpd': 'dias de mora|dias mora|逾期天数',
    'bucket': 'tramo|账龄|阶段|stage|bucket',
    'principal': 'capital|本金',
    'total_due': 'saldo|deuda|total a pagar|应还金额|应还总额',
    'assigned_date': 'assignment date|fecha asignacion|fecha de asignacion|分案日期',
    'due_date': 'vencimiento|fecha de vencimiento|到期日',
    'raw_agent_ref': 'agent|agente|asesor|gestor|cobrador|usuario|催收员|工号|账号|催收员姓名',
    'currency': 'moneda|币种',
    'external_tx_id': 'tx id|transaction id|id pago|transaccion|referencia|交易号|流水号',
    'paid_amount': 'amount|payment|monto|pago|monto pagado|importe|回款金额|还款金额',
    'paid_date_ve': 'fecha pago ve',
    'paid_at': 'payment date|paid date|fecha pago|fecha de pago|fecha|回款日期|还款时间|回款时间',
}


def text(v):
    return '' if v is None else str(v).strip()


def norm(v):
    return re.sub(r'[^a-z0-9\u4e00-\u9fff]', '', unicodedata.normalize('NFKD', v.casefold()))


def money(raw, sep=None):
    value = re.sub(r'[\s$€£¥₱]', '', text(raw))
    value = re.sub(r'^(USD|MXN|ARS|PEN|COP|S/)', '', value, flags=re.I)
    require(0 < len(value) <= 40 and re.fullmatch(r'[0-9.,]+', value))
    if '.' in value and ',' in value:
        sep = '.' if value.rfind('.') > value.rfind(',') else ','
    if sep is None and re.fullmatch(r'[1-9][0-9]{0,2}[.,][0-9]{3}', value):
        raise ValueError('Ambiguous amount: configure import_mapping.decimal_sep')
    if not sep:
        sep = ',' if ',' in value else '.'
        if value.count(sep) > 1:
            sep = '.' if sep == ',' else ','
    group = ',' if sep == '.' else '.'
    whole, mark, fraction = value.partition(sep)
    require(not mark or re.fullmatch('[0-9]{1,6}', fraction))
    if group in whole:
        require(re.fullmatch(r'[0-9]{1,3}(?:' + re.escape(group) + r'[0-9]{3})+', whole))
    whole = whole.replace(group, '')
    require(0 < len(whole) <= 13)
    micros = int(Decimal(whole + '.' + fraction) * 1000000)
    require(micros <= MAX)
    return micros


def stamp(raw, formats=DATES):
    value = text(raw)
    if SERIAL.fullmatch(value):
        serial = Decimal(value)
        require(20000 <= serial <= 80000)
        date = datetime(1899, 12, 30) + timedelta(microseconds=int(serial * 86400000000))
    else:
        try:
            date = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            for fmt in formats:
                try:
                    date = datetime.strptime(
                        value,
                        fmt + (' %H:%M:%S' if value.count(':') == 2 else ' %H:%M' if ':' in value else ''),
                    )
                    break
                except ValueError:
                    continue
            else:
                raise ValueError('date')
    if date.tzinfo is None:
        date = date.replace(tzinfo=VE_TZ)
    return date.astimezone(timezone.utc).replace(tzinfo=None), date.astimezone(VE_TZ).date().isoformat()


def _stream(data, filename, spec, sheets=None):
    if filename.lower().endswith('.csv'):
        try:
            content = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            content = data.decode('latin1')
        aliases = spec.get('columns', {}).get(
            'external_case_id', ['external_case_id'] + ALIASES['external_case_id'].split('|')
        )
        names = {norm(a) for a in ([aliases] if isinstance(aliases, str) else aliases)}

        def score(separator):
            width = 0
            rows = csv.reader(StringIO(content), delimiter=separator)
            for i, row in enumerate(islice(rows, spec.get('header_row', 15)), 1):
                if i == spec.get('header_row', i):
                    width = max(width, len(row))
                    if any(norm(v) in names for v in row):
                        return (True, len(row))
            return (False, width)

        delimiter = max(',;', key=score)
        yield from csv.reader(StringIO(content, newline=''), delimiter=delimiter, strict=True)
    else:
        require(filename.lower().endswith('.xlsx'))
        from openpyxl import load_workbook

        with ZipFile(BytesIO(data)) as archive:
            require(sum(f.file_size for f in archive.infolist()) <= 64 * 1024**2)
        book = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            if sheets is not None:
                sheets.extend(ws.title for ws in book.worksheets)
            sheet = book[spec['sheet_name']] if 'sheet_name' in spec else book.worksheets[0]
            yield from excel_rows(sheet, book)
        finally:
            book.close()


def excel_rows(sheet, book):
    # Keep the original XML decimal lexeme instead of openpyxl's binary number
    # conversion. The parser is local to this stream, including in threaded WSGI.
    from openpyxl.styles.numbers import BUILTIN_FORMATS, is_datetime
    from openpyxl.worksheet._reader import WorkSheetParser, VALUE_TAG

    class ExactNumber(str):
        pass

    class ExactSheet(WorkSheetParser):
        def parse_cell(self, element):
            style = int(element.get('s', 0))
            is_number = element.get('t', 'n') == 'n'
            numeric = is_number and style not in self.date_formats
            if numeric:
                element.set('t', 'str')
            cell = super().parse_cell(element)
            if is_number and style in self.date_formats and cell['value'] is not None:
                # openpyxl turns date-only cells into datetimes at midnight.
                serial = Decimal(element.findtext(VALUE_TAG))
                if not 20000 <= serial <= 80000:
                    cell['value'] = '#INVALID_DATE'
                elif isinstance(cell['value'], datetime) and serial == serial.to_integral_value():
                    fmt = book._cell_styles[style].numFmtId
                    pattern = BUILTIN_FORMATS.get(fmt, '') if fmt < 164 else book._number_formats[fmt - 164]
                    if is_datetime(pattern) == 'date':
                        cell['value'] = cell['value'].date()
            if numeric and cell['value'] is not None:
                raw = element.findtext(VALUE_TAG)
                if re.fullmatch(r'-?[0-9]{1,32}(?:\.[0-9]{1,32})?(?:[eE][+-]?[0-9]{1,2})?', raw):
                    d = Decimal(raw)
                    cell['value'] = ExactNumber(
                        format(d.to_integral_value() if d == d.to_integral_value() else d, 'f')
                    )
                else:
                    raise ValueError('Invalid number')
            return cell

    with sheet._get_source() as source:
        reader = ExactSheet(
            source,
            sheet._shared_strings,
            data_only=True,
            epoch=book.epoch,
            date_formats=book._date_formats,
            timedelta_formats=book._timedelta_formats,
        )
        previous = 0
        for index, cells in reader.parse():
            require(previous < index <= 100000 and len(cells) <= 256)
            for _ in range(previous + 1, index):
                yield ()
            previous = index
            row = []
            for cell in cells:
                col = cell['column']
                require(len(row) < col <= 256)
                row.extend([None] * (col - len(row) - 1))
                row.append(cell['value'])
            yield row


def field_aliases(field):
    return [norm(field), *map(norm, ALIASES[field].split('|'))]


def anchor(kind):
    return 'raw_agent_ref' if kind == 'daily_summary' else 'external_case_id'


def headers(data, filename, spec, kind=None, case_aliases=None):
    """Return only a bounded header projection. Never include sample rows."""
    require(0 < len(data) <= LIMIT and (kind is None or kind in KIND_FIELDS))
    sheets = []
    target = spec.get('header_row')
    case_names = field_aliases(anchor(kind))
    if case_aliases:
        names = [case_aliases] if isinstance(case_aliases, str) else case_aliases
        case_names = [norm(name) for name in names if norm(name)] + case_names
    if case_aliases or kind == 'daily_summary':
        # CSV delimiter scoring and header detection must recognize the same names.
        spec = dict(spec, columns={'external_case_id': case_names})
    best, index, previous_width = [], None, 0
    with closing(stream(data, filename, spec, sheets)) as rows:
        for i, cells in enumerate(islice(rows, target or 15), 1):
            require(len(cells) <= 256)
            row = [text(v) for v in cells if text(v)]
            identified = any(norm(v) in case_names for v in row)
            if target and i != target:
                # Refuse attempts to use a later detail row as a header.
                require(not identified)
                previous_width = max(previous_width, len(row))
                continue
            if target:
                require(identified or previous_width < 2 or len(row) > previous_width)
            if target or identified or len(row) > len(best):
                best, index = row, i
            if target or identified:
                break
    require(best and index is not None)
    positions, duplicates = {}, []
    for value in best:
        key = norm(label(value))
        require(key and not re.search(r'@|(?:\d[ .()+-]*){7}|[\r\n]', value))
        require(not re.fullmatch(r'[\d., /:+-]+', value))
        if key in positions and positions[key] not in duplicates:
            duplicates.append(positions[key])
        positions.setdefault(key, value)
    fields = KIND_FIELDS[kind] if kind else ALIASES
    suggested = {}
    for field in sorted(fields):
        candidates = case_names if field == anchor(kind) else field_aliases(field)
        for alias in candidates:
            if alias in positions:
                suggested[field] = positions[alias]
                break
    return dict(sheets=sheets, sheet_name=spec.get('sheet_name') or (sheets[0] if sheets else ''),
                header_row=index, headers=best, duplicate_headers=duplicates, suggested=suggested)


def records(data, filename, spec, kind=None):
    require(0 < len(data) <= LIMIT and (kind is None or kind in KIND_FIELDS))
    mapping = spec.get('columns', {})
    fields = KIND_FIELDS[kind] if kind else KIND_FIELDS['assignment'] | KIND_FIELDS['repayment'] | mapping.keys()
    explicit = {}
    for field in sorted(fields & mapping.keys()):
        aliases = mapping[field]
        explicit[field] = [norm(v) for v in (aliases if isinstance(aliases, list) else [aliases])]
    automatic = fields - mapping.keys() - set(spec.get('ignored_columns', ()))
    defaults = {k: field_aliases(k) for k in sorted(automatic)}
    case_aliases = explicit.get(anchor(kind), defaults.get(anchor(kind)))
    require(case_aliases)
    # Score CSV delimiters with the daily identifier, without changing the returned map.
    probe = dict(spec, columns={'external_case_id': case_aliases})
    header = None
    count = 0
    for i, cells in enumerate(stream(data, filename, probe), 1):
        require(i <= 50000 + spec.get('header_row', 15) and len(cells) <= 256)
        if header is None:
            require(i <= spec.get('header_row', 15))
            if i != spec.get('header_row', i):
                continue
            names = [norm(text(v)) for v in cells]
            positions = {v: j for j, v in enumerate(names) if v}
            # Ignore title rows. Reject ambiguous columns on the first matching header.
            if not any(v in positions for v in case_aliases):
                continue
            require(len(positions) == sum(bool(v) for v in names))
            header = {}
            for field, aliases in explicit.items():
                index = next((positions[v] for v in aliases if v in positions), None)
                require(index is not None and index not in header.values())
                header[field] = index
            reserved = set(header.values())
            for field, aliases in defaults.items():
                for alias in aliases:
                    if alias in positions and positions[alias] not in reserved:
                        header[field] = positions[alias]
                        break
            require(anchor(kind) in header and len(header) == len(set(header.values())))
            width = len(cells)
            yield dict(spec, header_row=i, columns={k: label(text(cells[j])) for k, j in header.items()})
            continue
        count += 1
        require(count <= 50000)
        first = next((text(v) for v in cells if text(v)), '')
        if not first or (
            spec.get('skip_summary_rows', True)
            and norm(first) in ('total', 'subtotal', 'grandtotal', 'totalgeneral', '合计', '总计', '小计')
        ):
            continue
        # A missing CSV quote around a decimal comma must never silently
        # truncate an amount and shift the following columns.
        if any(text(v) for v in cells[width:]):
            yield i, {}
            continue
        yield i, {k: cells[j] for k, j in header.items() if j < len(cells) and text(cells[j])}
    require(header is not None)


def clean(row, kind, spec, day, currency):
    values = {k: label(text(v)) for k, v in row.items()}
    require(values.get('currency', spec.get('default_currency', currency)).upper() == currency)

    def amount(key):
        return money(row[key], spec.get('decimal_sep') if type(row[key]) is str else '.')

    def date(key):
        return stamp(values[key], spec.get('date_formats', DATES))

    if kind == 'daily_summary':
        require(values.get('raw_agent_ref') and DAILY_STATS.intersection(values))
        include = spec.get('include_extensions', False)
        out = {k: values.get(k, '') for k in ('raw_agent_ref', 'bucket', 'department', 'team_group')}
        out.update(currency=currency, include_extensions=include, reported_rate_bps=None,
                   work_date_ve=date('work_date_ve')[1] if 'work_date_ve' in values else day)
        for k in ('assigned_count', 'followed_count', 'collected_count', 'extension_count'):
            value = values.get(k, '0')
            require(re.fullmatch(r'[0-9]+(?:[.,]0+)?', value))
            out[k] = int(Decimal(value.replace(',', '.')))
            require(out[k] <= 2147483647)
        for k in ('assigned_amount', 'collected_amount', 'extension_amount'):
            out[k + '_micros'] = amount(k) if k in values else 0
        for suffix, limit in (('_count', 2147483647), ('_amount_micros', MAX)):
            effective = out['collected' + suffix] + (out['extension' + suffix] if include else 0)
            require(effective <= limit)
            out['effective_collected' + suffix] = effective
        if 'reported_rate' in values:
            raw = values['reported_rate'].replace(',', '.')
            require(re.fullmatch(r'[0-9]+(?:[.][0-9]+)?(?:[Ee][+-]?[0-9]{1,3})?%?', raw))
            bps = Decimal(raw.rstrip('%')) * (100 if raw.endswith('%') else 10000)
            require(bps <= 100000)
            out['reported_rate_bps'] = int(bps.to_integral_value())
        return out

    out = dict(external_case_id=values['external_case_id'], currency=currency,
               raw_agent_ref=values.get('raw_agent_ref', ''))
    if kind == 'repayment':
        field = 'paid_at' if 'paid_at' in values else 'paid_date_ve'
        utc, paid = date(field)
        raw = values[field]
        # An explicit 00:00 is still an instant. Never infer precision from UTC midnight.
        date_only = Decimal(raw) % 1 == 0 if SERIAL.fullmatch(raw) else not re.search(r'[:Tt ]', raw)
        paid_amount = amount('paid_amount')
        require(paid_amount > 0)
        return dict(
            out,
            external_tx_id=values.get('external_tx_id', ''),
            paid_amount_micros=paid_amount,
            _date_only=date_only,
            paid_at_utc=utc,
            paid_date_ve=paid,
        )
    dpd = int(values.get('dpd', '0'))
    require(0 <= dpd <= 2147483647)
    bucket = next(
        (r['name'] for r in spec.get('bucket_ranges', []) if r['min_dpd'] <= dpd <= r['max_dpd']),
        values.get('bucket', ''),
    )
    phone = re.sub('[^0-9]', '', values.get('phone', ''))
    require(not values.get('phone') or len(phone) >= 10)
    require(
        'principal' in values
        or 'total_due' in values
        or not {'principal', 'total_due'}.intersection(spec.get('columns', {}))
    )
    return dict(
        out,
        assigned_date=date('assigned_date')[1] if 'assigned_date' in values else day,
        due_date=date('due_date')[1] if 'due_date' in values else None,
        debtor_name=values.get('debtor_name', ''),
        phone_tail=phone[-10:],
        identity_hash=fingerprint('identity', values['identity']) if 'identity' in values else '',
        dpd=dpd,
        bucket=bucket,
        principal_micros=amount('principal') if 'principal' in values else 0,
        total_due_micros=amount('total_due') if 'total_due' in values else None,
    )


def stream(data, filename, spec, sheets=None):
    # XLSX parsers can raise XML/zip/invalid-style exceptions with cell contents.
    try:
        yield from _stream(data, filename, spec, sheets)
    except Exception:
        raise ValueError('invalid spreadsheet') from None
