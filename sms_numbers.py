"""Destination validation is independent of the provider's wire format."""
import re
import phonenumbers as pn

CODES = {'mx': '52', 'co': '57', 'pe': '51', 'ar': '54'}
FORMATS = ('00', 'e164', 'digits', 'local', 'custom')


_SMS_COUNTRY_NAME_ALIASES = {
    'mx': ('mexico', 'méxico', 'méx', 'mex'),
    'co': ('colombia', 'col', 'colomb'),
    'pe': ('peru', 'per', 'perú'),
    'ar': ('argentina', 'arg', 'argent'),
}


def channel_country(config):
    """Legacy channels may store the country name only in the display name."""
    stored = (config['country'] or '').strip().lower()
    if stored in CODES:
        return stored
    key = stored or (config['name'] or '').strip().lower()
    return next((cc for cc, names in _SMS_COUNTRY_NAME_ALIASES.items() if key in names), '')


def address(raw, country, mobile=True):
    """Return a canonical destination or an explicit, non-repairable reason."""
    if country not in CODES:
        raise ValueError('route')
    if not isinstance(raw, str) or len(raw) > 64 or not re.fullmatch(r'[0-9+ ()\t\-\u00a0]+', raw):
        raise ValueError('format')
    s = re.sub(r'[ ()\t\-\u00a0]', '', raw)
    explicit = s.startswith(('+', '00'))
    if explicit:
        s = s[1:] if s.startswith('+') else s[2:]
    if not re.fullmatch('[0-9]+', s):
        raise ValueError('format')
    cc = CODES[country]
    if explicit:
        if not s.startswith(cc):
            raise ValueError('country')
        s = s[len(cc):]
    elif s.startswith(cc) and len(s) in {
            'mx': (12, 13), 'pe': (11,), 'co': (12,), 'ar': (12, 13)}[country]:
        s = s[len(cc):]
        explicit = True
    elif len(s) >= 11 and s[:2] in CODES.values() and not (country == 'ar' and len(s) == 12 and '15' in s):
        raise ValueError('country')
    if country == 'mx':
        if not explicit:
            s = re.sub(r'^(?:044|045|01)(?=[0-9]{10}$)', '', s)
        if len(s) == 11 and s.startswith('1'):
            s = s[1:]
        if len(s) != 10:
            raise ValueError('length')
    elif country in ('pe','co'):
        if not explicit and s.startswith('0'):
            s = s[1:]
        if len(s) != (9 if country == 'pe' else 10):
            raise ValueError('length')
        if mobile and not s.startswith('9' if country == 'pe' else '3'):
            raise ValueError('mobile')
    else:
        # Do not silently turn a ten-digit landline into an Argentine mobile.
        try:
            n = pn.parse('+54' + s if explicit else s, 'AR')
        except pn.NumberParseException:
            raise ValueError('length') from None
        if n.country_code != 54 or not pn.is_possible_number(n):
            raise ValueError('length')
        if mobile and pn.number_type(n) != pn.PhoneNumberType.MOBILE:
            raise ValueError('mobile')
        return pn.format_number(n, pn.PhoneNumberFormat.E164)
    return '+' + cc + s


def settings(data):
    mode = data.get('sms_format', '00')
    prefix = data.get('sms_prefix', '')
    if mode not in FORMATS or not isinstance(prefix, str) or not re.fullmatch('[0-9]{0,12}', prefix):
        raise ValueError('Formato SMS no válido')
    if bool(prefix) != (mode == 'custom'):
        raise ValueError('Revise el prefijo SMS personalizado')
    return mode, prefix


def wire(number, config):
    mode, prefix = settings(config)
    digits = number.removeprefix('+')
    if mode == 'local':
        cc = CODES[(config['country'] or '').lower()]
        if not digits.startswith(cc):
            raise ValueError('País incorrecto')
        return digits[len(cc):]
    return {'00':'00', 'digits':'', 'e164':'+', 'custom':prefix}[mode] + digits
