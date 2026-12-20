from flask import g
from types import SimpleNamespace
import re
import sms_numbers


def install(app, deps):
    _contact_scope_for_group = deps._contact_scope_for_group
    _sms_dial_country = deps._sms_dial_country

    def normalize_phone(phone, default_country='+52'):
        """Normalize a phone number to E.164-ish form: +<digits>.

    Rules:
    - Strip spaces, dashes, parentheses.
    - If it already starts with '+' or '00', keep it (00 converted to +).
    - If it starts with the country code without '+' (e.g. '52155...' with 12+ digits),
      prepend '+'.
    - Otherwise prepend the default country (Mexico +52 by default), removing any
      leading domestic '0'/'1' long-distance prefix.
    Returns the normalized string; invalid (empty/too short) input returned as-is.
    """
        if not phone:
            return phone
        p = re.sub(r'[\s\-\(\)]+', '', str(phone))
        if not p:
            return phone
        if p.startswith('+'):
            digits = p[1:]
            return '+' + digits
        if p.startswith('00'):
            return '+' + p[2:]
        digits = p
        # Already has country code (>=12 digits for MX 52+10, or generic 11+ with 52 prefix)
        if len(digits) == 12 and digits.startswith('52'):
            return '+' + digits
        if len(digits) >= 11 and not digits.startswith('0') and not digits.startswith('1'):
            # Looks like it already includes a country code
            return '+' + digits
        # Domestic number: strip leading 0/1 prefix for MX, prepend default country
        if digits.startswith('0') or digits.startswith('1'):
            digits = digits.lstrip('01') or digits
        return default_country + digits


    def _contact_phone(phone, country):
        # Contacts can include landlines and foreign numbers. Never coerce an
        # ambiguous input to another destination. SMS admission is stricter.
        raw = str(phone or '').strip()
        try:
            return sms_numbers.address(raw, country, mobile=False)
        except ValueError:
            return raw


    def _contact_country(user):
        # Contact entry (including non-senders) does not authorize any delivery.
        return _sms_dial_country(user) or normalize_country(user.get('country'))


    def _fmt_money(value):
        try:
            v = float(value or 0)
        except (TypeError, ValueError):
            v = 0.0
        return f"{v:.2f}"


    def build_contact_template_cache(db, phones):
        """Bulk-load contact fields needed for template variable substitution.

    Returns a dict keyed by normalized phone with keys:
    name, app_name, amount, discount_amount, payment_link.
    """
        cache = {}
        norm_phones = []
        for raw in phones or []:
            p = normalize_phone((raw or '').strip())
            if p:
                norm_phones.append(p)
        if not norm_phones:
            return cache
        stripped = [p.lstrip('+') for p in norm_phones]
        placeholders = ','.join('?' for _ in stripped)
        scope, params = _contact_scope_for_group('c', g.user['id'], g.user['role'], None)
        rows = db.execute(
            "SELECT phone, name, app_name, amount, discount_amount, payment_link FROM contacts c "
            "WHERE (" + scope + ") AND REPLACE(REPLACE(REPLACE(phone, ' ', ''), '-', ''), '+', '') IN ("
            + placeholders + ") ORDER BY c.id", params + stripped
        ).fetchall()
        for row in rows:
            r = dict(row)
            key = normalize_phone(r.get('phone') or '')
            entry = {
                'name': r.get('name') or '',
                'app_name': r.get('app_name') or '',
                'amount': r.get('amount') if r.get('amount') is not None else 0,
                'discount_amount': r.get('discount_amount') if r.get('discount_amount') is not None else 0,
                'payment_link': r.get('payment_link') or '',
            }
            cache[key] = entry
            cache[key.lstrip('+')] = entry
        return cache


    _SUPPORTED_COUNTRIES = ('mx', 'co', 'pe', 'ar')


    def normalize_country(country):
        """Normalize a country code to one of mx/co/pe/ar or ''."""
        c = (country or '').strip().lower()
        return c if c in _SUPPORTED_COUNTRIES else ''


    # International calling codes used to strip a leading country code before
    # applying a per-trunk dial-plan prefix (see infin8linx_make_call).
    _COUNTRY_CALLING_CODES = {'mx': '52', 'co': '57', 'pe': '51', 'ar': '54'}

    return SimpleNamespace(
        normalize_phone=normalize_phone, _contact_phone=_contact_phone,
        _contact_country=_contact_country, _fmt_money=_fmt_money,
        build_contact_template_cache=build_contact_template_cache,
        _SUPPORTED_COUNTRIES=_SUPPORTED_COUNTRIES, normalize_country=normalize_country,
        _COUNTRY_CALLING_CODES=_COUNTRY_CALLING_CODES
    )
