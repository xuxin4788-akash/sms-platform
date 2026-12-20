from core.time_utils import _today_range_sql
from datetime import datetime
from datetime import timedelta
from flask import g
from types import SimpleNamespace
import business_policy
import re


def install(app, deps):
    get_db = deps.get_db
    get_db_type = deps.get_db_type

    def _team_email_limit_value(db, team_admin_id):
        """daily_email_limit for a team_admin id (0 = sin limite)."""
        if not team_admin_id:
            return 0
        row = db.execute(
            "SELECT daily_email_limit FROM team_config WHERE team_admin_id=?",
            (team_admin_id,)
        ).fetchone()
        if row and row['daily_email_limit']:
            return int(row['daily_email_limit'])
        return 0


    def get_global_daily_email_limit(db):
        """Limite diario global de correos. 0 = sin limite."""
        row = db.execute(
            "SELECT MAX(global_daily_email_limit) AS g FROM team_config"
        ).fetchone()
        if row and row['g']:
            return int(row['g'])
        return 0


    def set_global_daily_email_limit(db, limit):
        """Persiste el limite global de correos."""
        existing = db.execute("SELECT COUNT(*) AS c FROM team_config").fetchone()
        if existing and existing['c']:
            db.execute("UPDATE team_config SET global_daily_email_limit=?", (limit,))
        else:
            admin_id = g.user['id'] if g.get('user') else 1
            db.execute(
                "INSERT INTO team_config (team_admin_id, global_daily_email_limit) "
                "VALUES (?, ?)",
                (admin_id, limit)
            )
        db.commit()


    def effective_daily_email_limit(db, user):
        """Limite diario de correos efectivo para un miembro: el mas estricto
    (menor positivo) entre el limite del equipo y el global. 0 = sin limite."""
        limits = []
        team_limit = _team_email_limit_value(db, user.get('team_creator_id'))
        if team_limit > 0:
            limits.append(team_limit)
        g_limit = get_global_daily_email_limit(db)
        if g_limit > 0:
            limits.append(g_limit)
        extra = business_policy.limit(db, user, 'mail')
        if extra:
            limits.append(extra)
        return min(limits) if limits else 0


    def count_today_emails(db, user_id):
        """Correos contabilizados hoy para un usuario: todo lo encolado hoy que se
    intentara entregar (sent/simulated/pending); se excluyen supresiones y
    fallos terminales para no contar destinatarios que no consumen envio."""
        # created_at se almacena en UTC naive; el cupo diario usa el dia local de
        # Venezuela (UTC-4) con intervalo UTC semiabierto (igual que SMS: fecha UTC
        # vs fecha local romperia el conteo 20:00-23:59 VE).
        row = db.execute(
            "SELECT COUNT(*) as cnt FROM email_records "
            "WHERE created_by=? AND " + _today_range_sql('created_at', db) +
            " AND status IN ('sent','simulated','pending')",
            (user_id,)
        ).fetchone()
        return int(row['cnt']) if row and row['cnt'] else 0



    def _export_filename(prefix):
        """Build a filesystem-safe, timestamped CSV filename: prefix_YYYYMMDD_HHMMSS.csv.
    Timestamp is Venezuela local time (UTC-4) so exported file names match the
    VE business period the data represents."""
        return f"{prefix}_{(datetime.utcnow() - timedelta(hours=4)).strftime('%Y%m%d_%H%M%S')}.csv"


    def _parse_hhmm(value):
        if not value or not isinstance(value, str):
            return None
        m = re.match(r'^(\d{1,2}):(\d{2})$', value.strip())
        if not m:
            return None
        h, mi = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mi <= 59:
            return h, mi
        return None


    def _setting_get(key, default=''):
        db = get_db()
        cur = db.execute("SELECT value FROM system_settings WHERE key=?", (key,))
        row = cur.fetchone()
        if not row:
            return default
        return row['value'] if isinstance(row, dict) else row[0]


    def _setting_set(key, value, commit=True):
        db = get_db()
        if get_db_type() == 'postgres':
            db.execute(
                """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, NOW())
            ON CONFLICT (key) DO UPDATE
            SET value=EXCLUDED.value, updated_at=NOW()
            """,
                (key, str(value)),
            )
        else:
            db.execute(
                """
            INSERT INTO system_settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE
            SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            """,
                (key, str(value)),
            )
        # P1-04: allow the caller to defer the commit and group several writes
        # (e.g. auto-clear DELETE + success-date) into ONE atomic transaction.
        if commit:
            db.commit()



    def _row_with_dates(row, date_cols):
        """Return a dict(row) with datetime columns normalized to the
    'YYYY-MM-DD HH:MM:SS' string the SPA parses. SQLite already returns such
    strings; PostgreSQL returns datetime objects that Flask would otherwise
    JSON-serialize as RFC-822 (new Date() then shows 'Invalid Date')."""
        d = dict(row)
        for k in date_cols:
            v = d.get(k)
            if isinstance(v, datetime):
                d[k] = v.strftime('%Y-%m-%d %H:%M:%S')
            elif isinstance(v, str) and '.' in v:
                # SQLite may return 'YYYY-MM-DD HH:MM:SS.ffffff'; drop fractional seconds
                head = v.split('.', 1)[0]
                if len(head) == 19:
                    d[k] = head
        return d

    return SimpleNamespace(
        _team_email_limit_value=_team_email_limit_value,
        get_global_daily_email_limit=get_global_daily_email_limit,
        set_global_daily_email_limit=set_global_daily_email_limit,
        effective_daily_email_limit=effective_daily_email_limit,
        count_today_emails=count_today_emails, _export_filename=_export_filename,
        _parse_hhmm=_parse_hhmm, _setting_get=_setting_get, _setting_set=_setting_set,
        _row_with_dates=_row_with_dates
    )
