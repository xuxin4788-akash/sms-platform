"""Atomic, team-scoped onboarding of existing employees."""

from datetime import datetime
import re
from uuid import uuid4

from auth.passwords import hash_batch
from core.spreadsheet import InvalidSheet, read, workbook
from auth.session import actor_lock_ids
from database.locks import lock_users
from . import accounts, application, directory, risk, workflow

HEADERS = [
    'Nombre completo *',
    'País *',
    'Líder *',
    'Código de líder',
    'Número de empleado (opcional)',
    'Teléfono *',
    'Documento de identidad',
    'Correo electrónico',
    'Binance ID',
    'Notas',
]
COUNTRIES = {'ve': 'Venezuela', 'bo': 'Bolivia'}


def catalog(db, team):
    leads = {r['username']: r['id'] for r in directory.leaders(db, team)}
    active = set(leads.values())
    codes = {
        (r['lead_id'], r['country']): r['code']
        for r in db.execute(
            """SELECT c.lead_id,c.country,c.code FROM staff_lead_codes c
           JOIN users u ON u.id=c.lead_id WHERE u.team_creator_id=?""",
            (team,),
        ).fetchall()
        if r['lead_id'] in active
    }
    return leads, codes


def template(db, team):
    leads, codes = catalog(db, team)
    mapping = [
        (name, COUNTRIES[cc], codes[uid, cc])
        for name, uid in leads.items()
        for cc in COUNTRIES
        if (uid, cc) in codes
    ]
    columns = [
        ['Países', *COUNTRIES.values()],
        ['Líderes', *leads],
        ['Códigos de líder', *sorted(set(codes.values()))],
        [],
        *zip(('Líder', 'País', 'Código'), *mapping),
    ]
    return workbook(
        'plantilla_empleados.xlsx',
        'Empleados',
        HEADERS,
        [],
        'Catálogos',
        columns,
        {1: 'A', 2: 'B', 3: 'C'},
        [
            'Complete los campos con * (hasta 500 empleados). Los demás son opcionales. Use formato de texto.',
            'El líder admite mayúsculas y minúsculas. Deje el código vacío para usar el configurado para su país.',
            'Número: 2, 002, A2 y A-2 se guardan como A-002. Use 1 a 9 dígitos o deje vacío para numeración automática.',
            'Venezuela: celular de 10 dígitos (412, 414, 416, 422, 424 o 426). Ejemplo: 0424-1234567.',
            'Documento: 4 a 48 letras o dígitos. Se eliminan espacios, puntos, comas y guiones.',
            'Binance ID: 1 a 32 dígitos, se eliminan espacios. Notas: hasta 500 caracteres.',
            'Se crea una cuenta personal con contraseña inicial 123456. Es obligatorio cambiarla al iniciar sesión.',
        ],
        501,
    )


def problem(row, field, error):
    return dict(row=row, field=field, error=error)


def employee_number(code, value):
    # Numeric codes require a hyphen to distinguish them from a bare sequence.
    if re.fullmatch('[0-9]+', value):
        seq = value
    elif value.startswith(code + '-'):
        seq = value[len(code) + 1:]
    elif value.startswith(code) and value[len(code):].isdigit():
        seq = value[len(code):]
    else:
        raise risk.StaffError(400, f'El número debe comenzar con {code}- / 工号前缀应为 {code}-')
    if not re.fullmatch('[0-9]{1,9}', seq) or int(seq) == 0:
        raise risk.StaffError(400, 'Secuencia inválida: use 1 a 999999999 / 工号序号须为 1 至 999999999')
    return f'{code}-{int(seq):03d}'


def parse(db, team, upload):
    rows = read(upload, 500, HEADERS)
    leads, codes = catalog(db, team)
    aliases = {}
    for username in leads:
        aliases.setdefault(username.casefold(), []).append(username)
    errors, people, numbers, identities = [], [], set(), set()
    for i, values, invalid in rows:

        def bad(field, msg='Valor no válido / 内容无效'):
            errors.append(problem(i, field, msg))

        for key in invalid:
            bad(key, 'Use formato de texto y vuelva a pegar / 请设为文本格式后重新粘贴')
        name, country, lead, code, number, phone, identity, email, payout, notes = values.values()
        name, country, lead, code, number = (v.strip() for v in (name, country, lead, code, number))
        email = email.strip()
        cc = next((k for k, v in COUNTRIES.items() if country.lower() in (k, v.lower())), None)
        names = aliases.get(lead.casefold(), [])
        if lead not in leads and len(names) == 1:
            lead = names[0]
        lid = leads.get(lead)
        code, number = code.upper(), number.upper()
        if len(name) > 100 or not name.isprintable() or not any(c.isalpha() for c in name):
            bad('full_name')
        if not cc:
            bad('country')
        if not lid:
            if names:
                bad('lead', 'Líder ambiguo: use el nombre exacto / 组长名有歧义，请按原大小写填写')
            else:
                bad('lead', f'Líder no encontrado: {lead} / 未找到该组长')
        if lid and cc:
            expected = codes.get((lid, cc))
            if not expected:
                bad('code', 'El líder no tiene código para este país / 该组长在此国家尚未配置代号，请先在“组长代号”中设置')
            elif code and code != expected:
                bad('code', f'El código para {lead} ({cc.upper()}) debe ser {expected} / 该组长对应代号应为 {expected}')
            else:
                code = expected
                if number:
                    try:
                        number = employee_number(code, number)
                    except risk.StaffError as exc:
                        bad('number', exc.message)
                    else:
                        if number in numbers:
                            bad('number', f'Número repetido: {number} / 表内工号重复')
                        numbers.add(number)
        if cc == 've':
            try:
                phone = risk.normalize_phone(cc, phone)
            except risk.InvalidMobile as exc:
                bad('contact_phone', exc.message)
        else:
            phone = phone.strip()
        if cc != 've' and (not phone or not phone.isprintable() or len(phone) > 64):
            bad('contact_phone')
        if len(notes) > 500 or not notes.isprintable():
            bad('notes')
        if email:
            try:
                application.validate({'email': email}, {'country': cc or 've'})
            except risk.StaffError:
                bad('email', 'Correo inválido: use nombre@dominio.com / 邮箱格式无效，请填写完整邮箱地址')
        if payout:
            payout = re.sub(r'\s+', '', payout)
            if not re.fullmatch('[0-9]{1,32}', payout):
                bad('payout_account', 'Binance ID: use 1 a 32 dígitos / Binance ID 须为 1-32 位纯数字')
        ih = None
        if identity:
            try:
                identity = risk.normalize_identity(identity)
            except risk.StaffError as exc:
                bad('identity', exc.message)
            else:
                ih = risk.fingerprint('identity', identity)
                if ih in identities:
                    bad('identity', 'Documento repetido / 证件重复')
                identities.add(ih)
        people.append(
            dict(
                row=i,
                full_name=name,
                country=cc,
                lead_name=lead,
                lead_id=lid,
                code=code,
                number=number,
                phone=phone,
                identity=identity,
                ih=ih,
                email=email,
                payout=payout,
                notes=notes,
            )
        )
    if errors:
        raise InvalidSheet(errors)
    for p in people:
        p['ph'] = risk.fingerprint('phone', p['phone'], legacy=True)
    return people


def reserve(db, people):
    errors = []
    risk.risk_lock(db)
    for p in people:
        number = p['number']
        if not number:
            continue
        workflow.number_lock(db, number)
        if db.execute(
            """SELECT 1 FROM staff_profiles WHERE number=? UNION ALL
                SELECT 1 FROM users WHERE username=? AND deleted_at IS NULL""",
            (number, number),
        ).fetchone():
            errors.append(problem(p['row'], 'number', 'Número ocupado / 工号已占用'))
            continue
        seq = int(number.rsplit('-', 1)[1])
        db.execute(
            """UPDATE staff_lead_codes SET next_seq=? WHERE lead_id=? AND country=? AND next_seq<=?""",
            (seq + 1, p['lead_id'], p['country'], seq),
        )
    if errors:
        raise InvalidSheet(errors, 409)
    for p in people:
        if not p['number']:
            try:
                p['number'] = workflow.issue(db, p['lead_id'], p['country'])
            except risk.StaffError as exc:
                raise InvalidSheet([problem(p['row'], 'number', exc.message)], 409) from exc


def import_people(db, team, actor, upload, recheck):
    uid = actor['id']
    people = parse(db, team, upload)
    db.rollback()
    passwords = hash_batch(['123456'] * len(people))
    lock_users(db, *actor_lock_ids(actor), team, *(p['lead_id'] for p in people))
    recheck()
    if db.db_type == 'postgres':
        db.execute("SELECT pg_advisory_xact_lock(hashtext('staff_lead_codes'))").fetchone()
    leads, codes = catalog(db, team)
    stale = [
        problem(p['row'], 'code', 'Actualice la plantilla / 请更新模板')
        for p in people
        if leads.get(p['lead_name']) != p['lead_id'] or codes.get((p['lead_id'], p['country'])) != p['code']
    ]
    if stale:
        raise InvalidSheet(stale, 409)
    reserve(db, people)
    now = datetime.utcnow()
    items, alerts = [], []
    for p, password in zip(people, passwords, strict=True):
        pid = uuid4().hex
        db.execute(
            """INSERT INTO staff_profiles(id,number,full_name,stage,enabled,team_id,lead_id,country,
            confirmed_at,created_by,created_at,updated_at,source,contact_phone,phone_hash,identity_hash,
            email,payout_account,payout_confirmed_at,notes)
            VALUES (?,?,?,'confirmed',1,?,?,?,?,?,?,?,'legacy_import',?,?,?,?,?,?,?)""",
            (
                pid,
                p['number'],
                p['full_name'],
                team,
                p['lead_id'],
                p['country'],
                now,
                uid,
                now,
                now,
                p['phone'],
                p['ph'],
                p['ih'],
                p['email'],
                p['payout'],
                now if p['payout'] else None,
                p['notes'],
            ),
        )
        if p['identity']:
            application.save_identity(db, pid, p['identity'], uid)
        profile = dict(
            p,
            id=pid,
            team_id=team,
            stage='confirmed',
            portal_user_id=None,
            enabled=True,
            resigned_at=None,
            portal_access_until=None,
        )
        try:
            accounts.create_account(db, profile, password_hash=password)
        except risk.StaffError as exc:
            raise InvalidSheet([problem(p['row'], 'number', exc.message)], 409) from exc
        workflow.log(db, profile, 'confirmed', 'legacy_import', uid, issued=p['number'])
        hits = risk.matches(db, risk.phone_hashes(p['country'], p['phone'], p['ph']), p['ih'])
        warning = workflow.log_hits(db, profile, uid, hits)
        if warning:
            alerts.append(dict(row=p['row'], id=pid, **warning))
        items.append(
            dict(id=pid, **{k: p[k] for k in ('row', 'number', 'full_name', 'country', 'lead_name')})
        )
    return dict(ok=True, imported_count=len(items), items=items, blacklist_alerts=alerts)
