"""Client catalogs: validate the entire sheet before applying a team-locked delta."""

import re
from datetime import datetime
from uuid import uuid4

from core.spreadsheet import InvalidSheet, read, workbook
from . import stages
from .imports import insert

HEADERS = ['Código cliente *', 'Nombre cliente *', 'País *', 'Moneda *', 'Etapas']


def template():
    return workbook(
        'plantilla_clientes_etapas.xlsx',
        'Clientes',
        HEADERS,
        [],
        'Catálogos',
        [
            ['País', 'MX', 'CO', 'PE', 'AR', 'VE', 'BO', 'CL', 'EC', 'US'],
            ['Moneda', 'MXN', 'COP', 'PEN', 'ARS', 'USD', 'VES', 'BOB'],
        ],
        {2: 'A', 3: 'B'},
        [
            'País (2 letras) y moneda (3 letras). Los catálogos son ejemplos. 国家两位字母，币种三位，字典仅供参考。',
            'Etapas opcionales separadas por coma, punto y coma o salto de línea. 阶段可选，用逗号、分号或换行分隔。',
            'Código o código:nombre / 代号或代号:名称 — S0, S1, S2 / S0:首日, S1:早期',
            'Repita los datos del cliente para añadir más etapas. 同一甲方可分多行填写，前四列须一致。',
            'Solo se agregan, actualizan o restauran las etapas indicadas. No cambie país ni moneda.',
            '已有甲方仅增补、更新或恢复列出的阶段，不可更改国家或币种。',
        ],
        501,
        advisory=True,
    )


def parse(upload):
    groups, errors = {}, []
    for i, values, invalid in read(upload, 500, HEADERS):
        code, name, country, currency, items = (v.strip() for v in values.values())
        for field in invalid:
            errors.append(dict(row=i, field=field, error='Use texto / 请使用文本'))
        for field, value, pattern in zip(
            HEADERS,
            (code, name, country, currency),
            (r'[^\0]{1,120}', r'[^\0]{1,120}', r'[a-zA-Z]{2}', r'[a-zA-Z]{3}'),
        ):
            if not re.fullmatch(pattern, value, re.S):
                errors.append(dict(row=i, field=field, error='Valor inválido / 格式错误'))
        attrs = dict(name=name, country=country.upper(), currency=currency.upper())
        group = groups.setdefault(code, dict(attrs=attrs, rows=[], entries={}))
        group['rows'].append(i)
        if attrs != group['attrs']:
            errors.append(dict(row=i, field='Cliente', error='Datos contradictorios / 甲方资料冲突'))
        entries = group['entries']
        for part in re.split('[,，;；\n\r]', items):
            if not part.strip():
                continue
            pair = re.split('[:：]', part, maxsplit=1)
            key, title = pair[0].strip(), pair[-1].strip()
            if not stages.valid_code(key) or not 1 <= len(title) <= 100 or key.lower() in entries:
                errors.append(dict(row=i, field='Etapas', error='Etapa inválida o repetida / 阶段无效或重复'))
                continue
            entries[key.lower()] = dict(code=key, name=title, sort_order=len(entries) + 1)
    if errors:
        raise InvalidSheet(errors)
    return groups


def apply(db, team, actor, groups):
    existing = {
        r['code']: r for r in db.execute('SELECT * FROM case_clients WHERE team_id=?', (team,)).fetchall()
    }
    current = {(s['client_id'], s['code'].lower()): s for s in stages.dictionary(db, team)}
    errors = []
    for code, group in groups.items():
        old = existing.get(code)
        if old and (
            not old['is_active'] or any(old[k].upper() != group['attrs'][k] for k in ('country', 'currency'))
        ):
            errors.extend(
                dict(
                    row=i,
                    field='Cliente',
                    error='Cliente inactivo o país/moneda incompatible / 甲方停用或国家币种冲突',
                )
                for i in group['rows']
            )
    if errors:
        raise InvalidSheet(errors, 409)
    now = datetime.utcnow()
    clients, new, updates = [], [], []
    restored = 0
    for code, group in groups.items():
        old = existing.get(code)
        cid = old['id'] if old else uuid4().hex
        common = dict(team_id=team, created_by=actor, created_at=now, updated_at=now, is_active=True)
        if not old:
            clients.append(dict(common, id=cid, code=code, **group['attrs']))
        for lower, entry in group['entries'].items():
            stage = current.get((cid, lower))
            if stage:
                restored += int(not stage['is_active'])
                updates.append(
                    (
                        entry['code'] if not stage['is_active'] else stage['code'],
                        entry['name'],
                        entry['sort_order'],
                        now,
                        team,
                        stage['id'],
                    )
                )
            else:
                new.append(dict(common, id=uuid4().hex, client_id=cid, **entry))
    insert(db, 'case_clients', clients)
    insert(db, 'case_stages', new)
    for params in updates:
        db.execute(
            "UPDATE case_stages SET code=?,name=?,sort_order=?,updated_at=?,is_active=TRUE WHERE team_id=? AND id=?",
            params,
        )
    return dict(
        ok=True,
        clients_created=len(clients),
        clients_updated=len(groups) - len(clients),
        stages_created=len(new),
        stages_reactivated=restored,
        stages_updated=len(updates) - restored,
    )
