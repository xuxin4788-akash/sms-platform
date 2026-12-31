"""Validate the entire pulse before writing either daily aggregate."""
from datetime import datetime, timedelta
import re
from urllib.parse import unquote, urlsplit

VE_OFFSET = timedelta(hours=4)
EXCLUDED = ('whatsapp.com', 'whatsapp.net', 'wa.me')
UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', re.I)


def site_key(url):
    if not isinstance(url, str) or len(url) > 4096 or '\\' in url or not url.isprintable():
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme not in ('http','https') or not parts.hostname or parts.username is not None:
            return None
        host = parts.hostname.encode('idna').decode('ascii').lower().rstrip('.')
        if not re.fullmatch(r'[a-z0-9.-]{1,253}', host) or '..' in host or parts.port == 0:
            return None
        if any(host == domain or host.endswith('.'+domain) for domain in EXCLUDED):
            return None
        path = unquote(parts.path, errors='strict')
    except (ValueError, UnicodeError):
        return None
    if not path.isprintable() or any(c in path for c in '%?#\\'):
        return None
    result = []
    for segment in filter(None, path.split('/')):
        if result and result[-1].lower() in ('apply','capture','l'):
            result.append(':id')
            break
        if segment.isdecimal() or UUID.fullmatch(segment) or len(segment) >= 16:
            segment = ':id'
        result.append(segment)
    group = '/' + '/'.join(result)
    if len(group.encode()) <= 1024:
        return host, group


def number(data, key, limit, default=0):
    value = data.get(key, default)
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError
    return value


def parse(data):
    if not isinstance(data, dict):
        raise ValueError
    delta = number(data, 'delta_sec', 90, None)
    seconds = [number(data, k, delta) for k in ('active_sec','idle_sec','unfocused_sec')]
    focus = data.get('focused_state', 'unknown')
    if type(focus) is bool:
        focus = 'focused' if focus else 'unfocused'
    sites = data.get('sites', [])
    if (sum(seconds) > delta or focus not in ('focused','unfocused','unknown')
            or not isinstance(sites, list) or len(sites) > 100):
        raise ValueError
    counters = [number(data, 'max_idle_sec', 86400),
                number(data, 'idle_5m_count', 1), number(data, 'idle_10m_count', 1)]
    clean = []
    for site in sites:
        if not isinstance(site, dict):
            raise ValueError
        key = site_key(site.get('url'))
        if key:
            stay = number(site, 'stay_sec', delta)
            clean.append((*key, number(site, 'visit_count', 100, 1), stay, number(site, 'active_sec', stay)))
    return focus, seconds + counters, sorted(clean)


def record(db, p, pulse):
    focus, totals, sites = pulse
    now = datetime.utcnow()
    day = (now - VE_OFFSET).date().isoformat()
    scope = (p['profile_id'], day, p['team_id'], p['lead_id'])
    db.execute('UPDATE desktop_sessions SET last_seen_at=?,last_focus_state=? WHERE id=?',
               (now, focus, p['session_id']))
    greatest = 'GREATEST' if db.db_type == 'postgres' else 'MAX'
    db.execute(f"""INSERT INTO desktop_activity_daily
        (profile_id,work_date_ve,team_id,lead_id,staff_number,active_sec,idle_sec,unfocused_sec,
         max_idle_sec,idle_5m_count,idle_10m_count,online_state,focused_state,app_version,
         first_seen_at,last_seen_at,updated_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,'online',?,?,?,?,?)
        ON CONFLICT(profile_id,work_date_ve) DO UPDATE SET
         active_sec=desktop_activity_daily.active_sec+excluded.active_sec,
         idle_sec=desktop_activity_daily.idle_sec+excluded.idle_sec,
         unfocused_sec=desktop_activity_daily.unfocused_sec+excluded.unfocused_sec,
         max_idle_sec={greatest}(desktop_activity_daily.max_idle_sec,excluded.max_idle_sec),
         idle_5m_count=desktop_activity_daily.idle_5m_count+excluded.idle_5m_count,
         idle_10m_count=desktop_activity_daily.idle_10m_count+excluded.idle_10m_count,
         online_state=excluded.online_state,focused_state=excluded.focused_state,
         app_version=excluded.app_version,last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""",
        (*scope, p['number'], *totals, focus, p['app_version'], now, now, now))
    for site in sites:
        db.execute("""INSERT INTO desktop_site_daily
            (profile_id,work_date_ve,team_id,lead_id,host,path_group,visit_count,stay_sec,active_sec,
             first_seen_at,last_seen_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(profile_id,work_date_ve,host,path_group) DO UPDATE SET
             visit_count=desktop_site_daily.visit_count+excluded.visit_count,
             stay_sec=desktop_site_daily.stay_sec+excluded.stay_sec,
             active_sec=desktop_site_daily.active_sec+excluded.active_sec,
             last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at""", (*scope, *site, now, now, now))
    db.commit()
    return day
