"""Infinity submission telemetry. Never used to determine quotas or settlement."""
from datetime import datetime, timedelta
import re

SCHEMA = """CREATE TABLE IF NOT EXISTS sms_carrier_audit (
    record_id BIGINT NOT NULL, token TEXT NOT NULL, channel_id INTEGER NOT NULL,
    country TEXT NOT NULL, reserved_at TIMESTAMP NOT NULL, rate_micros BIGINT NOT NULL,
    local_parts INTEGER NOT NULL, carrier_parts INTEGER, outcome TEXT NOT NULL DEFAULT 'pending',
    code INTEGER, source TEXT, PRIMARY KEY(record_id,token)
)"""
INDEX = "CREATE INDEX IF NOT EXISTS sms_carrier_time ON sms_carrier_audit(reserved_at,channel_id)"

REQUEST = {
    101: 'Falta un campo obligatorio / 缺少必填字段',
    102: 'Revise la hora del servidor (±10 s) / 时间验证失败，请检查服务器时钟',
    103: 'SPID inexistente / 接口账号不存在',
    104: 'Firma o contraseña incorrecta / 密码或签名不匹配',
    105: 'Sin ruta disponible / 无可用通道',
    106: 'Configuración incorrecta / 配置错误',
    107: 'Número bloqueado / 号码在黑名单中',
    108: 'Mensaje demasiado largo / 内容超长',
    109: 'Revise parámetros y saldo / 请核查参数解析及扣费情况',
    110: 'IP no autorizada / IP 受限',
    111: 'Límite por número / 号码发送次数受限',
    120: 'Error del proveedor / 供应商系统错误',
}
ITEM = {k: REQUEST[k] for k in (105,107,108,120)}
ITEM.update({106:'Plantilla incorrecta / 模板错误',109:'Cobro fallido / 扣费失败',
             130:'Contenido no válido / 内容无法解析'})


def ready(config):
    return bool(config and config.get('is_active', True)
                and re.fullmatch(r'[a-zA-Z0-9.-]+(?::[0-9]{1,5})?',config.get('domain') or '')
                and all((config.get(k) or '').strip() for k in ('spid','api_pwd')))


def reserve(db, rows, country, rate, retry):
    # Only records enrolled by the new sender are eligible, even on recovery/retry.
    ids = [r['id'] for r in rows]
    origin = 'AND EXISTS (SELECT 1 FROM sms_carrier_audit a WHERE a.record_id=r.id)' if retry else ''
    db.execute(f"""INSERT INTO sms_carrier_audit
        (record_id,token,channel_id,country,reserved_at,rate_micros,local_parts)
        SELECT id,dispatch_token,api_config_id,?,quota_reserved_at,?,billed_segments
        FROM sms_records r WHERE id IN ({','.join('?' for _ in ids)}) {origin}""",
        [country,round(float(rate)*1000000),*ids])


def finish(db, rid, token, status, code, source, parts):
    # Missing/invalid counts and rejected sends are never treated as zero segments.
    count = None
    if status == 'sent' and re.fullmatch(r'[1-9][0-9]{0,8}',str(parts)):
        count = int(parts)
    db.execute("""UPDATE sms_carrier_audit SET outcome=?,code=?,source=?,carrier_parts=?
                  WHERE record_id=? AND token=? AND outcome='pending'""",
               (status,code,source,count,rid,token))


def report(db, lo, hi):
    # Wall clock comparison is a diagnostic, not proof of external NTP sync.
    clock = 'clock_timestamp() AT TIME ZONE \'UTC\'' if db.db_type=='postgres' else "strftime('%Y-%m-%d %H:%M:%f','now')"
    stamp = db.execute('SELECT '+clock+' AS stamp').fetchone()['stamp']
    drift = (datetime.utcnow()-datetime.fromisoformat(str(stamp))).total_seconds()
    channels = []
    for cfg in db.execute('SELECT * FROM sms_api_configs ORDER BY id').fetchall():
        channels.append(dict(id=cfg['id'],name=cfg['name'],active=bool(cfg['is_active']),
                             ready=ready(dict(cfg)),format=cfg['sms_format']))
    rows = db.execute("""SELECT channel_id,country,COUNT(*) AS attempts,
        SUM(CASE WHEN outcome='failed' THEN 1 ELSE 0 END) AS rejected,
        SUM(CASE WHEN outcome IN ('pending','verifying') THEN 1 ELSE 0 END) AS uncertain,
        SUM(CASE WHEN outcome='sent' AND carrier_parts IS NULL THEN 1 ELSE 0 END) AS missing,
        COUNT(carrier_parts) AS comparable,
        SUM(CASE WHEN carrier_parts IS NOT NULL THEN local_parts ELSE 0 END) AS platform,
        COALESCE(SUM(carrier_parts),0) AS carrier,
        SUM(CASE WHEN carrier_parts<>local_parts THEN 1 ELSE 0 END) AS mismatches,
        COALESCE(SUM((carrier_parts-local_parts)*rate_micros),0) AS delta_micros,
        SUM(CASE WHEN code=102 THEN 1 ELSE 0 END) AS clock_errors
        FROM sms_carrier_audit WHERE reserved_at>=? AND reserved_at<?
        GROUP BY channel_id,country ORDER BY channel_id,country""",(lo,hi)).fetchall()
    return dict(channels=channels,clock_delta=round(drift,3),
                rows=[{k:str(r[k]) if k=='country' else int(r[k]) for k in r.keys()} for r in rows])


# One shared guard per channel across workers. No credentials or customer data.
GUARD = """CREATE TABLE IF NOT EXISTS sms_channel_guard (
    channel_id INTEGER PRIMARY KEY, blocked_until TIMESTAMP NOT NULL, code INTEGER NOT NULL
)"""
PAUSE = 'Canal SMS en pausa por error de API. Revise la configuración / 接口异常，通道暂缓提交，请管理员检查配置'


def blocked(db, channel):
    return bool(channel and db.execute(
        "SELECT 1 FROM sms_channel_guard WHERE channel_id=? AND blocked_until>datetime('now')",
        (channel,)).fetchone())


# Provider request codes and per-recipient states have distinct namespaces.
# E.g. 106 means bad configuration at request level but a template rejection per item.
REQUEST_ERRORS = frozenset((101, 102, 103, 104, 105, 106, 109, 110, 120))
ITEM_ERRORS = REQUEST_ERRORS - {106}


def chargeable(status, code, source):
    if status == 'sent':
        return code == 0
    if status == 'verifying':
        return code == -2 and source != 'item'
    errors = ITEM_ERRORS if source == 'item' else REQUEST_ERRORS
    return status == 'failed' and bool(code and code > 0 and code not in errors)


def trip(db, channel, code):
    # Request-level failures only. A bad recipient must not disable the route.
    if not channel or (code not in REQUEST_ERRORS and code not in (-3, -4)):
        return False
    seconds = 300 if code in (102,103,104,106,110) else 30
    until = datetime.utcnow() + timedelta(seconds=seconds)
    db.execute("""INSERT INTO sms_channel_guard(channel_id,blocked_until,code)
        VALUES(?,?,?) ON CONFLICT(channel_id) DO UPDATE
        SET blocked_until=excluded.blocked_until,code=excluded.code
        WHERE sms_channel_guard.blocked_until<excluded.blocked_until""",
        (channel, str(until), code))
    return True
