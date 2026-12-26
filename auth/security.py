"""Session configuration and browser write policy shared across Flask routes."""
from datetime import timedelta
import os
import re
import secrets
from urllib.parse import urlsplit

from flask import jsonify, request
from flask_cors import CORS

CALLBACKS = frozenset({'voice_cdr_callback', 'voice_cdr_status_callback',
                       'email_sns_callback', 'email_inbound_sns', 'email_unsubscribe'})
# These routes already prohibit cross-origin reads, even from an allowed origin.
PRIVATE = r'api/(?:auth/impersonate(?:/.*)?|my-extension|users/refill-extensions|extensions|staff-portal/payout-capture/.*|staff(?:/.*)?)$'
LOCAL = re.compile(r'^https?://(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?$')


def valid_origin(value):
    try:
        parts = urlsplit(value)
        return (value == 'capacitor://localhost' or
                (parts.scheme in ('https','http') and parts.hostname and
                 parts.username is None and parts.port != 0 and
                 value == parts.scheme + '://' + parts.netloc and
                 not re.search(r'[\s,\\*]', value)))
    except ValueError:
        return False


def configure(app):
    production = app.config['APP_ENVIRONMENT'] not in ('test','development')
    key = os.environ.get('FLASK_SECRET_KEY','')
    if production and (len(key.strip()) < 32 or key.strip() in {
            'change_me_in_production_use_random_hex','generate_a_random_hex_string_here'}):
        raise RuntimeError('Set a strong FLASK_SECRET_KEY before starting production')
    app.config.update(SECRET_KEY=key or secrets.token_hex(32),
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=production or os.getenv('SESSION_COOKIE_SECURE','0').lower()
                      in ('1','true','yes','on'),
                      PERMANENT_SESSION_LIFETIME=timedelta(days=31))
    raw = os.getenv('CORS_ALLOWED_ORIGINS','').strip()
    origins = [s.strip().lower() for s in raw.split(',') if s.strip()] if raw else [
        'capacitor://localhost','http://localhost','https://localhost']
    if not all(valid_origin(o) for o in origins):
        raise RuntimeError('CORS_ALLOWED_ORIGINS requires exact origins')
    patterns = [re.compile('^'+re.escape(o)+'$',re.I) for o in origins]
    if not production and not raw:
        patterns.append(LOCAL)
    CORS(app, origins=patterns, supports_credentials=True, always_send=False,
         resources={rf'^/(?!{PRIVATE}).*': {}})

    @app.before_request
    def protect_writes():
        if request.path.startswith('/api/auth/impersonate') and request.headers.get('Sec-Fetch-Site','same-origin') not in ('same-origin','none'):
            return jsonify(error='Origen inválido'),403
        if request.method not in ('POST','PUT','PATCH','DELETE') and not request.path.startswith('/api/auth/impersonate'):
            return
        if request.method=='POST' and request.endpoint in CALLBACKS:
            return
        site = request.headers.get('Sec-Fetch-Site','').lower()
        origin = request.headers.get('Origin')
        def denied():
            return jsonify(error='Origen inválido'),403
        external = site in ('cross-site', 'same-site')
        if external and not origin:
            return denied()
        if origin is None:
            # Native clients may send neither browser header.
            if not request.referrer:
                return
            try:
                ref = urlsplit(request.referrer)
                origin = ref.scheme+'://'+ref.netloc
            except ValueError:
                return denied()
        origin = origin.lower()
        if not valid_origin(origin):
            return denied()
        scheme = 'https' if production else request.scheme
        if not external and origin == scheme+'://'+request.host.lower():
            return
        if re.fullmatch('/'+PRIVATE, request.path) or not any(p.fullmatch(origin) for p in patterns):
            return denied()
