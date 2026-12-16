"""Separate encrypted storage for provider credentials, never platform login passwords."""
import base64
import csv
import io
import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA = """CREATE TABLE IF NOT EXISTS extension_secrets (
    extension_id INTEGER PRIMARY KEY REFERENCES extensions(id) ON DELETE CASCADE,
    ciphertext TEXT NOT NULL)"""


def cipher():
    raw = os.environ.get('EXTENSION_KEY', '')
    if not re.fullmatch('[0-9a-f]{64}', raw):
        raise ValueError('Clave del servidor no configurada / 服务器未配置分机密钥')
    return AESGCM(bytes.fromhex(raw))


def store(db, row, password):
    nonce = os.urandom(12)
    data = cipher().encrypt(nonce, password.encode(), str(row['id']).encode())
    db.execute("""INSERT INTO extension_secrets(extension_id,ciphertext) VALUES (?,?)
        ON CONFLICT(extension_id) DO UPDATE SET ciphertext=excluded.ciphertext""",
        (row['id'], base64.b64encode(nonce + data).decode()))


def reveal(row):
    data = base64.b64decode(row['ciphertext'])
    return cipher().decrypt(data[:12], data[12:], str(row['id']).encode()).decode()


def rows(file):
    if file.filename.lower().endswith('.xls'):
        raise ValueError('Use XLSX / 请使用 XLSX')
    if file.filename.lower().endswith('.xlsx'):
        from openpyxl import load_workbook
        book = load_workbook(file, read_only=True, data_only=False)
        try:
            for sheet in book.worksheets:
                for cells in sheet.iter_rows():
                    if any(c.data_type in ('f','e') for c in cells):
                        raise ValueError()
                    yield [c.value for c in cells]
        finally:
            book.close()
    else:
        text = file.read().decode('utf-8-sig')
        header = text.lstrip().splitlines()[0] if text.strip() else ''
        delim = next((d for d in ('\t',';',',') if d in header), ',')
        yield from csv.reader(io.StringIO(text), delimiter=delim, strict=True)


def parse(file, normalize):
    # Explicit column headings distinguish credentials from legacy multi-number lists.
    numbers, passwords = [], {}
    paired = False
    excel = file.filename.lower().endswith('.xlsx')
    for row in rows(file):
        if not row or not any(str(v or '').strip() for v in row):
            continue
        first = str(row[0] if row[0] is not None else '').strip()
        second = str(row[1] if len(row)>1 and row[1] is not None else '')
        if first.lower() in ('extension','extensión','ext','extnumber','分机号','分机','账号'):
            paired = second.strip().lower() in ('password','contraseña','clave','密码','分机密码')
            if second.strip() and not paired or any(row[2:]):
                raise ValueError()
            continue
        if not paired:
            # Never interpret an unlabelled password column as another extension.
            if any(v is not None and str(v).strip() for v in row[1:]):
                raise ValueError()
            if excel and any(d in first for d in (',',';','\t')):
                raise ValueError()
            numbers.append(first)
            continue
        ext = normalize(first)
        if not ext or any(v is not None and str(v).strip() for v in row[2:]) or len(second)>256 or any(c in second for c in '\r\n\0'):
            raise ValueError()
        numbers.append(ext)
        if second.strip():
            if ext.lower() in passwords:
                raise ValueError()
            passwords[ext.lower()] = second
    return numbers, passwords
