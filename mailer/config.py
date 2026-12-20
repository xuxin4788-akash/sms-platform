import os
import re
from datetime import datetime
from types import SimpleNamespace

import mail_guard
from database import provider_secrets


def install(app, deps):
    _scope_where = deps._scope_where
    get_db = deps.get_db

    EMAIL_PROVIDER_PRESETS = {
        'microsoft365': {'label': 'Microsoft 365 (Outlook)', 'host': 'smtp.office365.com', 'port': 587, 'use_ssl': False, 'use_tls': True},
        'gmail':         {'label': 'Google Workspace (Gmail)', 'host': 'smtp.gmail.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
        'ses':           {'label': 'Amazon SES', 'host': 'email-smtp.us-east-1.amazonaws.com', 'port': 587, 'use_ssl': False, 'use_tls': True},
        'mailgun':       {'label': 'Mailgun', 'host': 'smtp.mailgun.org', 'port': 587, 'use_ssl': False, 'use_tls': True},
        'sendgrid':      {'label': 'SendGrid', 'host': 'smtp.sendgrid.net', 'port': 587, 'use_ssl': False, 'use_tls': True},
        'tencent':       {'label': 'Tencent Exmail', 'host': 'smtp.exmail.qq.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
        'aliyun':        {'label': 'Aliyun Enterprise', 'host': 'smtp.qiye.aliyun.com', 'port': 465, 'use_ssl': True, 'use_tls': False},
        'custom':        {'label': 'Otro / Personalizado', 'host': '', 'port': 587, 'use_ssl': False, 'use_tls': True},
    }


    EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


    def get_email_config_row():
        db = get_db()
        return db.execute("SELECT * FROM email_config ORDER BY id LIMIT 1").fetchone()


    def get_email_config():
        row = get_email_config_row()
        if not row:
            return None
        result = provider_secrets.read_row('email_config', row)
        if result.get('smtp_password'):
            result['password'] = result['smtp_password']
        return result


    def get_email_fixed_template_row():
        """Single-row fixed-email-template config (id=1). Returns None when the
    row has never been written (no fixed template configured yet)."""
        db = get_db()
        return db.execute("SELECT * FROM email_fixed_template WHERE id=1").fetchone()


    def get_email_fixed_template():
        row = get_email_fixed_template_row()
        if not row:
            return None
        return dict(row)


    EMAIL_PAUSED = 'El envio de correos esta pausado por el administrador.'


    def email_paused(cfg):
        return bool(cfg and not cfg.get('is_active'))


    def is_email_configured(cfg):
        return bool(cfg and not email_paused(cfg) and cfg.get('host') and cfg.get('username') and cfg.get('password')
                    and cfg.get('from_email'))


    def _app_senders_map(team_creator_id=None):
        """Active APP name -> {from_email, from_name} (keys lower-cased/stripped).

    With team_creator_id given (a team_admin's id), only that team's own
    mappings are returned. With None, only the global defaults (NULL team) are
    returned. The enqueue path combines both (team first, then global fallback).
    """
        db = get_db()
        if team_creator_id is None:
            rows = db.execute(
                "SELECT app_name, from_email, from_name FROM email_app_senders "
                "WHERE is_active=1 AND team_creator_id IS NULL"
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT app_name, from_email, from_name FROM email_app_senders "
                "WHERE is_active=1 AND team_creator_id=?",
                (team_creator_id,)
            ).fetchall()
        out = {}
        for r in rows:
            email = (r['from_email'] or '').strip()
            if not email:
                continue
            out[(r['app_name'] or '').strip().lower()] = {
                'from_email': email,
                'from_name': (r['from_name'] or '').strip(),
            }
        return out


    def _mail_baseline(db):
        row = db.execute("SELECT micros FROM mail_billing_baseline WHERE id=1").fetchone()
        if not row:
            raise RuntimeError('Missing historical email rate')
        return int(row['micros'])


    # Keep the number of legacy rows separate. A captured zero is an actual rate.
    def _mail_amounts(alias):
        return f"""SUM(CASE WHEN {alias}.status='sent' AND {alias}.billed_micros IS NULL
                         THEN 1 ELSE 0 END) AS legacy_n,
               SUM(CASE WHEN {alias}.status='sent' THEN COALESCE({alias}.billed_micros,0)
                         ELSE 0 END) AS captured_micros"""


    def _mail_micros(row, baseline):
        return int(row['legacy_n'] or 0)*baseline + int(row['captured_micros'] or 0)


    def get_email_unit_price():
        """Precio unitario global por correo (email_config.unit_price). 0 si no hay."""
        row = get_email_config_row()
        if row and 'unit_price' in row.keys() and row['unit_price'] is not None:
            try:
                return round(float(row['unit_price']), 6)
            except (TypeError, ValueError):
                return 0.0
        return 0.0


    def _test_recipient_allowed(cfg,to_email):
        addr = to_email.strip().lower()
        if mail_guard.strict(cfg):
            allowed = {s.strip().lower() for s in os.getenv('MAIL_TEST_ADDRESSES','').split(',')}
            if addr not in allowed or mail_guard.held(addr) or not mail_guard.ready(get_db(),cfg):
                return False
        return not mail_guard.blocked(get_db(),addr)


    # ----- Per-APP sender addresses (direcciones de envio por APP) -------------
    def _sender_scope(user):
        """Team isolation for APP->sender mappings.
    Returns (own_team_id, is_admin). own_team_id is None for admins (see all).
    For a team_admin it is their own id; for a member / custom role it is their
    team admin's id (users.team_creator_id), so members see the SAME app set their
    team admin configured instead of an empty scope (which previously made the
    contact editor APP dropdown and the Excel template show no apps)."""
        if user['role'] == 'admin':
            return None, True
        if user['role'] == 'team_admin':
            return user['id'], False
        leader_id = user.get('team_creator_id')
        return (leader_id if leader_id else user['id']), False


    def _sender_team_clause(own_team_id):
        """SQL scope fragment for listing. Admin (own_team_id None) sees all rows;
    a team_admin sees its own team's rows + the global default (NULL team) rows
    read-only (marked team_creator_id is None)."""
        if own_team_id is None:
            return '1=1', ()
        return '(team_creator_id IS NULL OR team_creator_id = ?)', (own_team_id,)


    def _sender_can_edit(db, sid, own_team_id, is_admin):
        """Whether the current user may modify the given sender row.
    admin:yes; team_admin: rows owned by their team (team_creator_id = own id)
    plus the global system-default rows (team_creator_id IS NULL), so they can
    maintain every row they see in their list."""
        row = db.execute("SELECT team_creator_id FROM email_app_senders WHERE id=?", (sid,)).fetchone()
        if not row:
            return None, False
        if is_admin:
            return row, True
        tc = row['team_creator_id']
        return row, (tc == own_team_id or tc is None)


    # Columns accepted in the bulk-upload file (header, lower-cased, es/en aliases).
    _SENDER_BULK_HEADERS = {
        'app': ('app', 'app_name', 'nombre app', 'nombre de la app', 'aplicacion', 'appname'),
        'email': ('correo', 'correo remitente', 'email', 'from_email', 'remitente', 'correo electronico', 'e-mail'),
        'name': ('nombre remitente', 'nombre remitente (opcional)', 'from_name', 'nombre', 'alias', 'display name'),
        'active': ('activa', 'activo', 'estado', 'is_active', 'active', 'status'),
    }


    def _sender_bulk_header_map(fieldnames):
        """Map canonical keys (app/email/name/active) -> actual CSV column name."""
        mapping = {}
        norm = {}
        for f in fieldnames or []:
            key = ' '.join(str(f or '').strip().lower().split())
            norm[key] = f
        for canon, aliases in _SENDER_BULK_HEADERS.items():
            for a in aliases:
                if a in norm:
                    mapping[canon] = norm[a]
                    break
        return mapping


    def _sender_active_from_value(val):
        """Interpret an "activa" cell. Defaults to active for blank/unrecognized."""
        if val is None:
            return True
        s = str(val).strip().lower()
        if s in ('', 'activa', 'activo', 'si', 's', 'yes', 'y', 'true', '1', 'verdadero'):
            return True
        if s in ('inactiva', 'inactivo', 'no', 'n', 'no activa', 'false', '0', 'falso'):
            return False
        return True


    def _parse_sender_bulk_rows(file_storage):
        """Parse an uploaded .xlsx/.csv/.txt into a list of dicts
    {app_name, from_email, from_name, is_active}. Raises ValueError (Spanish) on
    structural failures. Per-row validation happens in the inserter so the
    response can report every bad row instead of failing the whole file.
    """
        filename = (file_storage.filename or '').lower()
        rows = []
        if filename.endswith('.xlsx'):
            try:
                from openpyxl import load_workbook
            except ImportError:
                raise ValueError('El servidor no tiene openpyxl instalado')
            try:
                wb = load_workbook(file_storage, read_only=True, data_only=True)
            except Exception as e:
                raise ValueError('No se pudo leer el archivo Excel: %s' % e)
            ws = wb.worksheets[0]
            iterator = ws.iter_rows(values_only=True)
            try:
                header = next(iterator)
            except StopIteration:
                return rows
            heads = [('' if c is None else str(c).strip()) for c in header]
            # Build a positional mapping by matching header text.
            pos = {}
            lower_heads = [' '.join(h.lower().split()) for h in heads]
            for canon, aliases in _SENDER_BULK_HEADERS.items():
                for a in aliases:
                    if a in lower_heads:
                        pos[canon] = lower_heads.index(a)
                        break
            if 'app' not in pos or 'email' not in pos:
                raise ValueError('El archivo debe contener columnas "APP" y "Correo remitente" en la primera fila.')
            for r in iterator:
                if r is None:
                    continue
                def _cell(key):
                    idx = pos.get(key)
                    if idx is None or idx >= len(r) or r[idx] is None:
                        return ''
                    return str(r[idx]).strip()
                app_name = _cell('app')
                email = _cell('email')
                if not app_name and not email:
                    continue
                rows.append({
                    'app_name': app_name,
                    'from_email': email,
                    'from_name': _cell('name'),
                    'is_active': _sender_active_from_value(_cell('active') if 'active' in pos else None),
                })
            return rows
        if filename.endswith('.xls'):
            raise ValueError('El formato .xls (Excel antiguo) no es compatible. Guarde el archivo como .xlsx y vuelva a intentarlo.')
        # CSV / TXT
        try:
            raw = file_storage.read()
            text = raw.decode('utf-8-sig', errors='replace') if isinstance(raw, (bytes, bytearray)) else str(raw)
        except Exception as e:
            raise ValueError('No se pudo leer el archivo: %s' % e)
        import csv as _csv
        import io as _io
        # Sniff the delimiter (comma or semicolon, common in es-LOC Excel CSVs).
        sample = text[:2048]
        try:
            dialect = _csv.Sniffer().sniff(sample, delimiters=',;\t')
            delimiter = dialect.delimiter
        except Exception:
            delimiter = ';' if sample.count(';') > sample.count(',') else ','
        reader = _csv.DictReader(_io.StringIO(text), delimiter=delimiter)
        mapping = _sender_bulk_header_map(reader.fieldnames)
        if 'app' not in mapping or 'email' not in mapping:
            raise ValueError('El archivo debe contener columnas "APP" y "Correo remitente" en la primera fila.')
        for row in reader:
            app_name = (row.get(mapping['app']) or '').strip()
            email = (row.get(mapping['email']) or '').strip()
            if not app_name and not email:
                continue
            from_name = (row.get(mapping['name']) or '').strip() if 'name' in mapping else ''
            is_active = _sender_active_from_value(row.get(mapping['active'])) if 'active' in mapping else True
            rows.append({
                'app_name': app_name,
                'from_email': email,
                'from_name': from_name,
                'is_active': is_active,
            })
        return rows


    def _email_scope_where(user, alias='r', mode='auto'):
        """Visibility scope for email records, mirroring SMS/voice. mode: auto|own|team."""
        return _scope_where(alias, user['id'], user['role'], mode)

    return SimpleNamespace(
        EMAIL_PAUSED=EMAIL_PAUSED,
        EMAIL_PROVIDER_PRESETS=EMAIL_PROVIDER_PRESETS,
        EMAIL_RE=EMAIL_RE,
        _app_senders_map=_app_senders_map,
        _email_scope_where=_email_scope_where,
        _mail_amounts=_mail_amounts,
        _mail_baseline=_mail_baseline,
        _mail_micros=_mail_micros,
        _parse_sender_bulk_rows=_parse_sender_bulk_rows,
        _sender_can_edit=_sender_can_edit,
        _sender_scope=_sender_scope,
        _sender_team_clause=_sender_team_clause,
        _test_recipient_allowed=_test_recipient_allowed,
        email_paused=email_paused,
        get_email_config=get_email_config,
        get_email_config_row=get_email_config_row,
        get_email_fixed_template=get_email_fixed_template,
        get_email_fixed_template_row=get_email_fixed_template_row,
        get_email_unit_price=get_email_unit_price,
        is_email_configured=is_email_configured,
    )
