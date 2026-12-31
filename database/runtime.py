from database import provider_secrets
from database.locks import lock_users
from staff import schema as staff_schema
from desktop_watch import schema as desktop_schema
from types import SimpleNamespace
import sys


def install(app, deps):
    _mail_baseline = deps._mail_baseline
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    init_db = deps.init_db
    internal_error = deps.internal_error

    def db_error(exc, db=None):
        """Uniform 500 DB-error response with best-effort rollback."""
        try:
            (db or get_db()).rollback()
        except Exception:
            pass
        return internal_error(exc)


    def log_send(action, details, status='success'):
        """Append a row to the send_logs audit table and commit."""
        db = get_db()
        db.execute(
            "INSERT INTO send_logs (action, details, status) VALUES (?, ?, ?)",
            (action, details, status)
        )
        db.commit()


    def table_columns(table):
        """Return the ordered column names of a table on the current backend."""
        db = get_db()
        if db.db_type == 'postgres':
            rows = db.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=current_schema() AND table_name=? ORDER BY ordinal_position", (table,)).fetchall()
            return [r['column_name'] if isinstance(r, dict) else r[0] for r in rows]
        return [r[1] for r in db.execute(f"PRAGMA table_info({table})").fetchall()]



    def lock_user_row(db, user_id):
        """Serializa, para un MISMO usuario, la secuencia 'leer contador diario +
    insertar lotes'. En produccion (PostgreSQL, multiples workers de Gunicorn)
    el chequeo de limite era un SELECT sin bloqueo: dos peticiones concurrentes
    podian leer 'quedan cupos' y ambas insertar, superando el tope al confirmar
    (TOCTOU). FOR UPDATE toma un lock de fila sobre users que se libera al
    hacer COMMIT, poniendo en cola el resto de envios de esa misma cuenta.
    En SQLite (P1-03) una escritura ya es serial tras el primer write, pero el
    chequeo de cupo ocurre ANTES de escribir: dos requests pueden leer el mismo
    cuento y ambos superan la validacion. BEGIN IMMEDIATE adquiere el lock de
    escritura ANTES de leer el contador (no lo adquiere un SELECT normal),
    serializando las comprobaciones de cupo entre conexiones.
    """
        lock_users(db, user_id)


    # ---- Limites diarios de CORREO (espejo de los de SMS) ----



    def _prepare_database(db_mode):
        # Called inside an application context, including maintenance processes.
        if db_mode == 'runtime':
            if get_db_type() != 'postgres':
                raise RuntimeError('Runtime mode requires PostgreSQL')
            db = get_db()
            role = db.execute("""
            SELECT rolname FROM pg_roles WHERE rolname=current_user AND rolname='sms_runtime'
            AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)
            AND NOT has_schema_privilege('public','CREATE')
            AND NOT has_database_privilege(current_database(),'CREATE')
            AND NOT EXISTS (SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid)
        """).fetchone()
            if not role:
                raise RuntimeError('Invalid runtime database privileges')
            provider_secrets.check_runtime(db)
            db.execute(staff_schema.contract())
            db.execute(desktop_schema.contract())
            db.execute('SELECT quota_country,quota_used FROM sms_attempts LIMIT 0')
            db.execute('SELECT billing_country,billing_micros,quota_used FROM sms_billed_attempts LIMIT 0')
            db.execute('SELECT chargeable FROM sms_records LIMIT 0')
            db.execute('SELECT blocked_until FROM sms_channel_guard LIMIT 0')
            db.execute('SELECT extension_id,ciphertext FROM extension_secrets LIMIT 0')
            db.execute('SELECT local_parts,carrier_parts FROM sms_carrier_audit LIMIT 0')
            db.execute('SELECT uid FROM business_access LIMIT 0')
            db.execute('SELECT billed_micros FROM email_records LIMIT 0')
            db.execute('SELECT claim_at FROM email_dispatch LIMIT 0')
            _mail_baseline(db)
            db.execute('SELECT uid,phase,last_ms FROM work_watch LIMIT 0')
            db.execute('SELECT beat FROM work_presence LIMIT 0')
            db.execute('SELECT issued FROM work_event LIMIT 0')
            db.execute('SELECT seen FROM work_inbox LIMIT 0')
            db.execute('SELECT call_key FROM infinity_cdr LIMIT 0')
        elif db_mode in ('legacy', 'migrate'):
            init_db()
            if db_mode == 'migrate':
                sys.exit(0)  # One-off maintenance process. Never start background workers.
        else:
            raise RuntimeError('Unknown SMS_DB_MODE')

    return SimpleNamespace(
        db_error=db_error, log_send=log_send, table_columns=table_columns,
        lock_user_row=lock_user_row, _prepare_database=_prepare_database
    )
