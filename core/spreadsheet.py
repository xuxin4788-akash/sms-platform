"""Bounded XLSX uploads and literal-text workbooks shared by bulk editors."""

from io import BytesIO
from zipfile import ZipFile
import re

from flask import jsonify, send_file

LIMIT = 2 * 1024**2
MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


class InvalidSheet(Exception):
    def __init__(self, errors=None, status=400, message='Revise el archivo Excel / 请检查 Excel 文件'):
        self.errors = errors or []
        self.status = status
        self.message = message

    def response(self):
        return jsonify(error=self.message, errors=self.errors), self.status


def workbook(filename, title, headers, rows, catalog, columns, lists, instructions, last, *, advisory=False):
    from xlsxwriter import Workbook

    output = BytesIO()
    with Workbook(
        output, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False}
    ) as book:
        main = book.add_worksheet(title)
        lookup = book.add_worksheet(catalog)
        help_sheet = book.add_worksheet('Instrucciones')
        header = book.add_format({'bold': True, 'bg_color': '#DDEEFF'})
        text = book.add_format({'num_format': '@'})
        for sheet in (main, lookup):
            sheet.freeze_panes(1, 0)
        for col, name in enumerate(headers):
            main.set_column(col, col, max(24, len(name) + 5), text)
            main.write_string(0, col, name, header)
        for i, row in enumerate(rows, 1):
            for j, value in enumerate(row):
                main.write_string(i, j, str(value if value is not None else ''), text)
        for j, column in enumerate(columns):
            lookup.set_column(j, j, 28 if column else 4)
            for i, item in enumerate(column):
                lookup.write_string(i, j, str(item), text if i else header)
        lookup.protect()
        for col, ref in lists.items():
            end = len(columns[ord(ref) - 65])
            if end > 1:
                main.data_validation(
                    1,
                    col,
                    last - 1,
                    col,
                    {
                        'validate': 'list',
                        'show_error': not advisory,
                        'source': f"='{catalog}'!${ref}$2:${ref}${end}",
                    },
                )
        help_sheet.set_column(0, 0, 115)
        for i, line in enumerate(instructions):
            help_sheet.write_string(i, 0, line)
    return attachment(output, filename)


def attachment(output, filename):
    output.seek(0)
    result = send_file(output, mimetype=MIME, as_attachment=True, download_name=filename)
    result.headers['Cache-Control'] = 'private, no-store'
    result.headers['X-Content-Type-Options'] = 'nosniff'
    return result


def read(upload, limit, headers, *, required=None, decimals=(), dates=()):
    from datetime import date, datetime
    from decimal import Decimal
    from openpyxl import load_workbook

    if not upload or not upload.filename.lower().endswith('.xlsx'):
        raise InvalidSheet()
    stream = BytesIO(upload.read(LIMIT + 1))
    if stream.getbuffer().nbytes > LIMIT:
        raise InvalidSheet(message='Máximo 2 MB / 最大 2 MB')
    try:
        with ZipFile(stream) as archive:
            entries = archive.infolist()
            if (
                len(entries) != len(set(archive.namelist()))
                or sum(item.file_size for item in entries) > 10 * LIMIT
            ):
                raise InvalidSheet()
            # Cached formulas may be empty, which would silently clear a stage.
            for path in archive.namelist():
                if path.endswith(('.xml', '.rels')):
                    data = archive.read(path)
                    if b'\x00' in data or b'<!DOCTYPE' in data or re.search(rb'<(?:\w+:)?f[\s/>]', data):
                        raise InvalidSheet(message='Use valores sin fórmulas / 请使用纯值，勿用公式')
        book = load_workbook(stream, read_only=True, data_only=True, keep_links=False)
        try:
            sheet = book.worksheets[0]
            sheet.reset_dimensions()
            # Do not trust the worksheet's declared dimensions or allow sparse
            # row numbers outside Excel's range to trigger unbounded iteration.
            raw = sheet.iter_rows()
            keys = [str(c.value or '').strip().removesuffix('*').strip() for c in next(raw)]
            while keys and not keys[-1]:
                keys.pop()
            expected = [h.removesuffix('*').strip() for h in headers]
            if required is None:
                valid = keys == expected
            else:
                valid = required <= set(keys) <= set(expected) and len(set(keys)) == len(keys)
            if not valid:
                raise InvalidSheet(message='Encabezados incorrectos / 表头错误')
            rows = []
            for i, cells in enumerate(raw, 2):
                if i > 1048576:
                    raise InvalidSheet()
                if not any(c.value is not None and str(c.value).strip() for c in cells):
                    continue
                if len(rows) >= limit:
                    raise InvalidSheet(message=f'Máximo {limit} filas / 最多 {limit} 行')
                values, invalid = dict.fromkeys(keys, ''), []
                for j, cell in enumerate(cells):
                    value = cell.value
                    if value is None:
                        continue
                    if j >= len(keys):
                        raise InvalidSheet()
                    key = keys[j]
                    if required and key not in required | {'Nota'}:
                        continue
                    if key in decimals and type(value) is float:
                        value = format(Decimal(str(value)), 'f')
                    if key in dates and isinstance(value, date):
                        if isinstance(value, datetime) and value.time() != datetime.min.time():
                            invalid.append(key)
                        value = value.isoformat()[:10]
                    if type(value) in (int, float) and abs(value) < 10**15 and int(value) == value:
                        value = str(int(value))
                    if not isinstance(value, str) or cell.data_type == 'e':
                        invalid.append(key)
                    else:
                        values[key] = value
                rows.append((i, values, invalid))
            if not rows:
                raise InvalidSheet(message='Sin datos / 没有数据行')
            return rows
        finally:
            book.close()
    except InvalidSheet:
        raise
    except Exception:
        raise InvalidSheet() from None
