"""Contacts cleanup registration and domain helpers."""
from types import SimpleNamespace
from datetime import datetime, timedelta
from flask import jsonify, request, session
from database.locks import job_lock


def install(app, deps):
    AUTO_CLEAR_LOCK_ID = deps.AUTO_CLEAR_LOCK_ID
    UNCATEGORIZED_RETENTION_DAYS = deps.UNCATEGORIZED_RETENTION_DAYS
    _job_wait = deps._job_wait
    _parse_hhmm = deps._parse_hhmm
    _setting_get = deps._setting_get
    _setting_set = deps._setting_set
    admin_required = deps.admin_required
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    internal_error = deps.internal_error
    log_send = deps.log_send
    login_required = deps.login_required

    def get_auto_clear_config():
        return {
            'enabled': str(_setting_get('auto_clear_enabled', 'true')).lower() in ('1', 'true', 'yes', 'on'),
            'time': _setting_get('auto_clear_time', '03:00'),
            'last_run_at': _setting_get('auto_clear_last_run_at', ''),
            'last_run_count': int(_setting_get('auto_clear_last_run_count', '0') or 0),
            'last_run_status': _setting_get('auto_clear_last_run_status', ''),
        }


    def set_auto_clear_config(enabled=None, time_str=None):
        if time_str is not None:
            parsed = _parse_hhmm(time_str)
            if parsed is None:
                raise ValueError('Hora invalida, use HH:MM')
            _setting_set('auto_clear_time', f'{parsed[0]:02d}:{parsed[1]:02d}')
        if enabled is not None:
            _setting_set('auto_clear_enabled', 'true' if enabled else 'false')


    def run_auto_clear_contacts(triggered_by='scheduler'):
        """Delete contacts older than the retention window of the owning user.

        - User with a category whose retention_days > 0: delete after those days.
        - User with NO category (category_id NULL): delete after
          UNCATEGORIZED_RETENTION_DAYS (1 day).
        - Category with retention_days = 0: retain forever.
        - Contacts without a creator (created_by NULL) are retained.
        Groups are NEVER deleted. SMS/voice records are always retained."""
        db = get_db()
        with job_lock(db, AUTO_CLEAR_LOCK_ID, 'auto_clear_contacts', transaction=True) as lock_acquired:
            return _clear_contacts_locked(db, triggered_by, lock_acquired)


    def _clear_contacts_locked(db, triggered_by, lock_acquired):
        try:
            if not lock_acquired:
                return {'status': 'locked', 'deleted': 0,
                        'details': 'Ya se esta ejecutando una limpieza'}

            # ---- Persistencia del ultimo exito (P1): reinicio / multi-worker ----
            # El loop de scheduler comprueba aqui, ya TRAS adquirir el lock de la
            # DB, si el dia calendario de Venezuela ya se completo con exito. Asi,
            # al reiniciar la app (o con varios workers Gunicorn) dentro del mismo
            # dia, la limpieza NO se repite: el estado vive en system_settings, no
            # solo en memoria. Los disparos manuales (admin) siempre se ejecutan.
            is_manual = str(triggered_by or '').startswith('admin')
            ve_today = (datetime.utcnow() - timedelta(hours=4)).date().isoformat()
            if not is_manual:
                last_done = _setting_get('auto_clear_last_success_ve_date', '')
                if last_done == ve_today:
                    return {'status': 'already_done', 'deleted': 0,
                            'details': 'Ya se ejecuto hoy (fecha persistida); se omite'}

            is_pg = get_db_type() == 'postgres'
            uncat_days = str(UNCATEGORIZED_RETENTION_DAYS)
            if is_pg:
                # COUNT: a LEFT JOIN lets us express both retention rules clearly.
                count_cur = db.execute(
                    """
                SELECT COUNT(*) AS c FROM contacts ct
                LEFT JOIN users u ON u.id = ct.created_by
                LEFT JOIN user_categories cat ON cat.id = u.category_id
                WHERE
                    (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                        AND ct.created_at < NOW() - (cat.retention_days::text || ' days')::interval)
                 OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                        AND ct.created_at < NOW() - (? || ' days')::interval)
                """,
                    (uncat_days,)
                )
                count_row = count_cur.fetchone()
                count = int((count_row['c'] if isinstance(count_row, dict) else count_row[0]) if count_row else 0)
                # DELETE (uncategorised owners, 1-day window)
                db.execute(
                    """
                DELETE FROM contacts ct
                WHERE EXISTS (
                    SELECT 1 FROM users u
                    WHERE u.id = ct.created_by AND u.category_id IS NULL
                ) AND ct.created_at < NOW() - (? || ' days')::interval
                """,
                    (uncat_days,)
                )
                # DELETE (categorised owners with a finite retention window)
                db.execute(
                    """
                DELETE FROM contacts ct
                WHERE EXISTS (
                    SELECT 1 FROM users u
                    JOIN user_categories cat ON u.category_id = cat.id
                    WHERE u.id = ct.created_by
                      AND cat.retention_days > 0
                      AND ct.created_at < NOW() - (cat.retention_days::text || ' days')::interval
                )
                """
                )
            else:
                # SQLite (no alias on the DELETE target table; use id IN subquery).
                count_cur = db.execute(
                    f"""
                SELECT COUNT(*) AS c FROM contacts ct
                LEFT JOIN users u ON u.id = ct.created_by
                LEFT JOIN user_categories cat ON cat.id = u.category_id
                WHERE
                    (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                        AND ct.created_at < datetime('now', '-' || cat.retention_days || ' days'))
                 OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                        AND ct.created_at < datetime('now', '-{UNCATEGORIZED_RETENTION_DAYS} days'))
                """
                )
                count_row = count_cur.fetchone()
                count = int((count_row['c'] if isinstance(count_row, dict) else count_row[0]) if count_row else 0)
                db.execute(
                    f"""
                DELETE FROM contacts
                WHERE id IN (
                    SELECT ct.id FROM contacts ct
                    LEFT JOIN users u ON u.id = ct.created_by
                    LEFT JOIN user_categories cat ON cat.id = u.category_id
                    WHERE
                        (cat.retention_days IS NOT NULL AND cat.retention_days > 0
                            AND ct.created_at < datetime('now', '-' || cat.retention_days || ' days'))
                     OR (u.category_id IS NULL AND ct.created_by IS NOT NULL
                            AND ct.created_at < datetime('now', '-{UNCATEGORIZED_RETENTION_DAYS} days'))
                )
                """
                )
            # P1-04: commit DELETE + all settings atomically in ONE transaction so
            # a crash between the delete and the success-date persist cannot cause
            # a repeated cleanup after restart (previously: DELETE committed here,
            # then each _setting_set committed again — a gap in between).
            now = datetime.utcnow().isoformat()
            _setting_set('auto_clear_last_run_at', now, commit=False)
            _setting_set('auto_clear_last_run_count', str(count), commit=False)
            _setting_set('auto_clear_last_run_status', 'ok', commit=False)
            # Solo los disparos automaticos bloquean la re-ejecucion del mismo dia
            # calendario VE (los manuales quedan registrados aparte y no bloquean).
            if not is_manual:
                _setting_set('auto_clear_last_success_ve_date', ve_today, commit=False)
            db.commit()

            details = f"Contactos expirados eliminados segun retencion por categoria: {count}; grupos conservados; disparado por: {triggered_by}"
            log_send('auto_clear_contacts', details, 'ok')
            app.logger.warning('auto_clear_contacts completed: %s', details)
            return {'status': 'success', 'deleted': count, 'details': details}
        except Exception as exc:
            db.rollback()
            try:
                _setting_set('auto_clear_last_run_status', f'error: {str(exc)[:200]}')
                log_send('auto_clear_contacts', f'Error: {str(exc)[:400]}', 'error')
            except Exception:
                pass
            app.logger.exception('auto_clear_contacts failed')
            raise


    # P1-04: in-process cache of the last successfully cleaned Venezuela calendar
    # day. After a successful run, this scheduler skips the DB round-trip
    # for the rest of the day (the
    # persisted auto_clear_last_success_ve_date remains the cross-process/restart
    # authority — it is re-checked inside run_auto_clear_contacts after taking the
    # lock).
    _AUTO_CLEAR_DONE_VE = None


    def _auto_clear_loop(stop=None):
        nonlocal _AUTO_CLEAR_DONE_VE
        app.logger.info('[auto-clear] background loop started')
        delay = 15
        while not _job_wait(stop, delay):
            delay = 30
            try:
                with app.app_context():
                    cfg = get_auto_clear_config()
                    # Schedule tasks fire on Venezuela business time (UTC-4);
                    # never on server-local time, which drifts by deployment region.
                    now = datetime.utcnow() - timedelta(hours=4)
                    if cfg['enabled']:
                        h, m = _parse_hhmm(cfg['time']) or (3, 0)
                        today = now.date().isoformat()
                        # Dont fire twice the same VE calendar day even when the
                        # process restarted / another worker already ran it: the
                        # guard lives in run_auto_clear_contacts (persisted date).
                        if (now.hour > h or (now.hour == h and now.minute >= m)) \
                                and today != _AUTO_CLEAR_DONE_VE:
                            try:
                                result = run_auto_clear_contacts(triggered_by='scheduler')
                                # P1-04: only mark the VE day as DONE when the run
                                # actually succeeded (or was already persisted by
                                # another worker). A 'locked' skip or a 'failed'
                                # exception must leave the cache empty so another
                                # worker / later tick retries.
                                status = result.get('status') if isinstance(result, dict) else ''
                                if status in ('success', 'already_done'):
                                    _AUTO_CLEAR_DONE_VE = today
                                elif status == 'locked':
                                    app.logger.info('[auto-clear] skipped: lock held by another worker; will retry')
                                else:
                                    app.logger.warning('[auto-clear] run returned unexpected status %r', status)
                            except Exception as exc:
                                app.logger.warning('[auto-clear] run failed: %s (DONE not marked)', exc)
            except Exception as exc:
                app.logger.warning('[auto-clear] loop error: %s', exc)


    @app.route('/api/config/auto-clear', methods=['GET'])
    @login_required
    @admin_required
    def api_auto_clear_config():
        return jsonify(get_auto_clear_config())


    @app.route('/api/config/auto-clear', methods=['PUT'])
    @login_required
    @admin_required
    def api_auto_clear_update():
        data = request.get_json() or {}
        enabled = data.get('enabled')
        time_str = data.get('time')
        if enabled is None and time_str is None:
            return jsonify({'error': 'No hay cambios'}), 400
        try:
            set_auto_clear_config(enabled=enabled, time_str=time_str)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        return jsonify(get_auto_clear_config())


    @app.route('/api/config/auto-clear/run-now', methods=['POST'])
    @login_required
    @admin_required
    def api_auto_clear_run_now():
        try:
            result = run_auto_clear_contacts(triggered_by=f'admin:{session.get("user_id")}')
            if isinstance(result, dict):
                status = result.get('status', '')
                if status == 'locked':
                    return jsonify({'success': False, 'error': result.get('details', 'limpieza en curso')}), 409
                if status == 'success':
                    return jsonify({'success': True, 'deleted': result.get('deleted', 0), 'status': status,
                                    'details': result.get('details', '')})
                return jsonify({'success': True, 'deleted': result.get('deleted', 0), 'status': status,
                                'details': result.get('details', '')})
            # Backward compatibility for any direct tuple usage
            count, details = result
            return jsonify({'success': True, 'deleted': count, 'details': details})
        except Exception as exc:
            return internal_error(exc)

    return SimpleNamespace(
        _auto_clear_loop=_auto_clear_loop,
        run_auto_clear_contacts=run_auto_clear_contacts,
        get_auto_clear_config=get_auto_clear_config,
        set_auto_clear_config=set_auto_clear_config,
    )
