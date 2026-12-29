"""Shared validation for remote collections applications, independent of HTTP."""
import json
import re
from datetime import datetime
from uuid import uuid4

from cryptography.exceptions import InvalidTag

from database.locks import share_users
from . import crypto, risk
from .risk import StaffError

STATES = (
    'Amazonas', 'Anzoátegui', 'Apure', 'Aragua', 'Barinas', 'Bolívar', 'Carabobo',
    'Cojedes', 'Delta Amacuro', 'Falcón', 'Guárico', 'Lara', 'La Guaira', 'Mérida',
    'Miranda', 'Monagas', 'Nueva Esparta', 'Portuguesa', 'Sucre', 'Táchira',
    'Trujillo', 'Yaracuy', 'Zulia', 'Distrito Capital',
)
PROVINCES = ('Beni','Chuquisaca','Cochabamba','La Paz','Oruro','Pando','Potosí','Santa Cruz','Tarija')


def country(data):
    value = data.get('country','ve')
    if value not in ('ve','bo'):
        raise StaffError()
    return value


POWER = ('Mini UPS', 'Powerbank', 'Estación de Energía', 'Planta Eléctrica', 'Ninguno')
QUESTIONS = ('avail_9_to_6', 'has_stable_internet', 'has_android', 'has_computer')
COLUMNS = ('first_names','last_names','email','age','contact_phone','residence_state',
           *QUESTIONS,'power_backup','power_backup_other')
INPUTS = {*COLUMNS, 'phone', 'identity'}
LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
DOMAIN = re.compile(r'(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}')


def required(value, limit):
    if not isinstance(value,str) or not value.strip() or len(value)>limit or not value.isprintable():
        raise StaffError()
    return value.strip()


def power(values, other):
    if not isinstance(other,str) or (other and not other.isprintable()) or len(other)>120:
        raise StaffError()
    other = other.strip()
    if (not isinstance(values,list) or any(v not in POWER for v in values)
            or len(set(values))!=len(values) or (not values and not other)
            or ('Ninguno' in values and (len(values)>1 or other))):
        raise StaffError()
    return json.dumps(values,ensure_ascii=False),other


def validate(data, current=None):
    """Return only whitelisted profile fields. Never include the raw identity."""
    fields = {}
    creating = current is None
    nation = country(data if creating else current)
    if creating:
        fields['country'] = nation
    for key in ('first_names','last_names'):
        if creating or key in data:
            value = required(data.get(key),100)
            if not any(c.isalpha() for c in value):
                raise StaffError()
            fields[key] = value
    if 'first_names' in fields or 'last_names' in fields:
        names = {**(current or {}), **fields}
        fields['full_name'] = ' '.join(required(names[k],100) for k in ('first_names','last_names'))
        if len(fields['full_name'])>100:
            raise StaffError()
    if creating or 'email' in data:
        email = required(data.get('email'),254)
        local,_,domain = email.partition('@')
        if len(local)>64 or not LOCAL.fullmatch(local) or not DOMAIN.fullmatch(domain):
            raise StaffError()
        fields['email'] = email
    if creating or 'age' in data:
        age = data.get('age')
        if type(age) is not int or not 18<=age<=80:
            raise StaffError()
        fields['age'] = age
    if creating or 'residence_state' in data:
        state = data.get('residence_state')
        if state not in (STATES if nation=='ve' else PROVINCES):
            raise StaffError()
        fields['residence_state'] = state
    for key in QUESTIONS:
        if creating or key in data:
            value = data.get(key)
            if type(value) is not int or value not in (0,1):
                raise StaffError()
            fields[key] = value
    if creating or 'power_backup' in data or 'power_backup_other' in data:
        previous = current or {}
        options = data.get('power_backup')
        if not creating and 'power_backup' not in data:
            options = json.loads(previous['power_backup'] or '[]')
        other = data.get('power_backup_other',previous.get('power_backup_other') or '')
        fields['power_backup'],fields['power_backup_other'] = power(options,other)
    if creating or 'phone' in data or 'contact_phone' in data:
        if 'phone' in data and 'contact_phone' in data:
            raise StaffError()
        phone = required(risk.normalize_phone(nation,data.get('contact_phone',data.get('phone'))),64)
        fields.update(contact_phone=phone,phone_hash=risk.fingerprint('phone',phone))
    if creating or 'identity' in data:
        value = risk.normalize_identity(data.get('identity'))
        fields['identity_hash'] = risk.fingerprint('identity',value)
    return fields


def document_audit(db, pid, actor, field, operation='save'):
    share_users(db, actor)
    db.execute("""INSERT INTO staff_document_log(profile_id,actor,operation,field,occurred_at)
                  VALUES (?,?,?,?,?)""", (pid, actor, operation, field, datetime.utcnow()))


def save_identity(db,pid,value,actor):
    key = crypto.cipher()
    if actor is not None:
        prior = db.execute("SELECT ciphertext FROM staff_documents WHERE profile_id=? AND field='identity'",(pid,)).fetchone()
        if prior:
            try:
                crypto.decrypt(key,pid,'identity',prior['ciphertext'])
            except (InvalidTag,ValueError):
                raise StaffError(503) from None
    encrypted = crypto.encrypt(key,pid,'identity',risk.normalize_identity(value).encode())
    db.execute("""INSERT INTO staff_documents(profile_id,field,ciphertext,version)
        VALUES (?,'identity',?,?) ON CONFLICT(profile_id,field) DO UPDATE
        SET ciphertext=excluded.ciphertext,version=excluded.version""",(pid,encrypted,uuid4().hex))
    if actor is not None:
        document_audit(db, pid, actor, 'identity', 'save')


def present(row):
    result = dict(row)
    result['qualification_flags'] = [k for k in QUESTIONS if result.get(k)==0]
    if 'power_backup' in result:
        result['power_backup'] = json.loads(result['power_backup'] or '[]')
    return result
