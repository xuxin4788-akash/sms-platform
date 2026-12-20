"""Request parsing and price validation shared by HTTP handlers."""
from datetime import datetime

from flask import abort, jsonify, make_response, request


def json_body():
    """Parse the JSON request body (empty dict when absent/invalid)."""
    return request.get_json(silent=True) or {}


def pagination_params(default_per_page=20, max_per_page=500):
    """Return (page, per_page, offset) from query args, clamped to sane bounds."""
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', default_per_page, type=int) or default_per_page
    per_page = max(1, min(per_page, max_per_page))
    return page, per_page, (page - 1) * per_page


def date_range_params():
    """Stripped (date_from, date_to) query args ('' when absent)."""
    start, end = (request.args.get(k, '').strip() for k in ('date_from', 'date_to'))
    try:
        for day in (start, end):
            if day and (datetime.strptime(day, '%Y-%m-%d').date().isoformat() != day or day == '9999-12-31'):
                raise ValueError
        if start and end and start > end:
            raise ValueError
    except ValueError:
        abort(make_response((jsonify(error='Rango de fechas inválido'), 400)))
    return start, end


def parse_unit_price(data, label=''):
    """Parse a non-negative unit price from request data. Returns (value, error).
    label (e.g. 'por SMS') customizes the error messages for channel-specific rows."""
    noun = (' ' + label) if label else ''
    try:
        value = round(float(data.get('unit_price') or 0), 6)
    except (TypeError, ValueError):
        return 0.0, f'El precio{noun} debe ser un numero valido'
    if value < 0:
        return 0.0, f'El precio{noun} no puede ser negativo'
    return value, None
