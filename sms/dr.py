from datetime import datetime, timedelta
from flask import jsonify, session
from core.http_utils import json_body
from database.locks import advisory_lock, job_lock
import os
import time
import sms_audit
from types import SimpleNamespace


def install(app, deps, dispatch):
    SMS_DR_STATE_NAMES = dispatch.SMS_DR_STATE_NAMES
    SMS_STATUS_CODES = dispatch.SMS_STATUS_CODES
    _job_wait = deps._job_wait
    _log_error = deps._log_error
    _setting_get = deps._setting_get
    _setting_set = deps._setting_set
    _sms_code = dispatch._sms_code
    _sms_mid = dispatch._sms_mid
    admin_required = deps.admin_required
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    get_sms_api_config = dispatch.get_sms_api_config
    internal_error = deps.internal_error
    invalidate_stats_cache = deps.invalidate_stats_cache
    login_required = deps.login_required
    sms_api_query_status = deps.sms_api_query_status
    sms_billing_segments = dispatch.sms_billing_segments

    SMS_RETENTION_LOCK_ID = 82347111


    # ============================================================
    # SMS records retention (optional, opt-in via SMS_RETENTION_DAYS)
    # ============================================================
    def run_sms_retention(triggered_by='scheduler'):
        """Delete sms_records older than SMS_RETENTION_DAYS (opt-in).

        This is DISABLED by default so old data is never removed unexpectedly.
        Set env SMS_RETENTION_DAYS=N (N>0) to keep only the last N days of
        sms_records and delete the rest. Voice/email records are untouched.
        A cross-worker lock guarantees a single gunicorn worker cleans.
        """
        db = get_db()
        days = int(os.environ.get('SMS_RETENTION_DAYS', '0') or 0)
        if days <= 0:
            return {'deleted': 0, 'retention_days': 0, 'enabled': False}
        try:
            with job_lock(db, SMS_RETENTION_LOCK_ID, 'sms_retention', transaction=True) as lock_acquired:
                if not lock_acquired:
                    app.logger.info('[sms-retention] skipped: another worker holds the lock')
                    return {'deleted': 0, 'retention_days': days, 'enabled': True, 'skipped': True}
                cutoff = datetime.utcnow() - timedelta(days=days)
                deleted = db.execute(
                    "DELETE FROM sms_records WHERE COALESCE(quota_reserved_at,created_at) < ?",
                    (cutoff,)
                ).rowcount
                db.commit()
                app.logger.info('[sms-retention] deleted %s rows older than %s days (%s)', deleted, days, triggered_by)
                return {'deleted': deleted, 'retention_days': days, 'enabled': True}
        except Exception as exc:
            db.rollback()
            return {'deleted': 0, 'retention_days': days, 'enabled': True, 'error': 'Error de limpieza', 'error_id': _log_error(exc)}


    def sms_retention_loop(stop=None):
        """Background worker: delete old sms_records every 6 hours when enabled."""
        app.logger.info('[sms-retention] background loop started')
        delay = 30
        while not _job_wait(stop, delay):
            delay = 21600
            try:
                with app.app_context():
                    days = int(os.environ.get('SMS_RETENTION_DAYS', '0') or 0)
                    if days > 0:
                        run_sms_retention('scheduler')
            except Exception as exc:
                app.logger.warning('[sms-retention] loop error: %s', exc)



    # ============================================================
    # SMS delivery report (DR) reconciliation — background sync
    # ============================================================

    # How long after submission we keep polling /sms/state before giving up.
    DR_POLL_WINDOW_HOURS = 72
    # Per-channel default cap for a windowed sync pass (backfill caps via max_records).
    DR_BATCH_LIMIT = 100
    # Advisory lock id so only one Gunicorn worker runs a DR sync per tick.
    DR_LOCK_ID = 82347110


    def apply_delivery_reports(db, items, channel_id, requested):
        """Accept only unambiguous replies for the exact original dispatch scope."""
        replies = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            mid = _sms_mid(item.get('msgid'))
            if mid and mid in requested:
                replies[mid] = _sms_code(item.get('state')) if mid not in replies else None
        updates = []
        for mid,state in sorted(replies.items()):
            if state not in (0,1,2):
                continue
            status = ('sent','delivered','failed')[state]
            stamp = "delivered_at=datetime('now')," if state==1 else ''
            changed = db.execute(f"""UPDATE sms_records SET {stamp} status=?,dr_state=?,dr_checked_at=datetime('now')
                WHERE id=? AND api_config_id=? AND msgid=? AND status='sent'""",
                (status,state,requested[mid],channel_id,mid))
            if changed.rowcount:
                updates.append(dict(msgid=mid,state=state,state_name=SMS_DR_STATE_NAMES[state]))
        return updates


    def _poll_sms_receipts(db, records, summary, manual=False):
        groups = {}
        for row in records:
            by_id = groups.setdefault(row['api_config_id'],{})
            mid = row['msgid']
            by_id[mid] = row['id'] if mid not in by_id else None
        updates = []
        for channel, ids in groups.items():
            cfg = get_sms_api_config(channel) if channel else None
            if not sms_audit.ready(cfg):
                summary['errors'].append('Sin canal original / 缺少原通道配置')
                continue
            mids = [mid for mid,rid in ids.items() if rid and mid and ',' not in mid]
            if len(mids)!=len(ids):
                summary['errors'].append('ID ambiguo / 消息 ID 存在歧义')
            for i in range(0,len(mids),100):
                chunk = mids[i:i+100]
                try:
                    result = sms_api_query_status(chunk,cfg)
                except Exception:
                    result = {}
                code = _sms_code(result.get('code')) if isinstance(result,dict) else -1
                if code!=0 or not isinstance(result.get('data'),list) or not result['data']:
                    summary['errors'].append(SMS_STATUS_CODES.get(code,f'Error de consulta ({code})'))
                    continue
                applied = apply_delivery_reports(db,result['data'],channel,{mid:ids[mid] for mid in chunk})
                db.commit()
                summary['checked'] += len(applied)
                summary['delivered'] += sum(u['state']==1 for u in applied)
                summary['failed'] += sum(u['state']==2 for u in applied)
                summary['channels'] += 1
                if manual:
                    updates.extend(applied)
                else:
                    time.sleep(0.4)
        return updates


    def _sms_dr_sync_impl(triggered_by='scheduler', backfill=False, max_records=None):
        """Poll /sms/state for recently submitted, not-yet-final messages.

        Groups pending records by api_config_id (channel) so the right
        credentials are used. Best-effort; never raises to the caller.
        Returns a summary dict. Caller (run_sms_dr_sync) holds the cross-worker
        advisory lock so this body runs in a single Gunicorn worker per tick.

        backfill=True: ignore the 72h window and reconcile every record still in
        'sent' (old records never polled). max_records caps how many rows a single
        run processes so an admin can drain the backlog in bounded chunks.
        """
        db = get_db()
        summary = {'checked': 0, 'delivered': 0, 'failed': 0, 'channels': 0, 'backfill': bool(backfill), 'errors': []}
        try:
            _setting_set('sms_dr_last_sync', datetime.utcnow().isoformat(timespec='seconds'))
            db.commit()
        except Exception:
            pass
        try:
            limit = int(max_records or 0) or (DR_BATCH_LIMIT * 4)
            limit = max(1, min(limit, 100000))
            if backfill:
                rows = db.execute(
                    """
                SELECT id, msgid, api_config_id FROM sms_records
                WHERE api_config_id IS NOT NULL AND status='sent' AND coalesce(msgid,'')<>''
                ORDER BY sent_at DESC LIMIT ?
                """,
                    (limit,)
                ).fetchall()
            else:
                rows = db.execute(
                    """
                SELECT id, msgid, api_config_id FROM sms_records
                WHERE api_config_id IS NOT NULL AND status='sent' AND coalesce(msgid,'')<>''
                  AND sent_at >= ?
                ORDER BY sent_at DESC LIMIT ?
                """,
                    ((datetime.utcnow() - timedelta(hours=DR_POLL_WINDOW_HOURS)).strftime('%Y-%m-%d %H:%M:%S'),
                     limit)
                ).fetchall()
            if not rows:
                return summary
            summary['pending'] = len(rows)

            _poll_sms_receipts(db,rows,summary)
        except Exception as exc:
            summary['errors'].append(str(exc)[:160])
            app.logger.warning('[sms-dr] sync error: %s', exc)
        app.logger.info('SMS DR sync (%s): %s', triggered_by, summary)
        return summary


    def run_sms_dr_sync(triggered_by='scheduler', backfill=False, max_records=None):
        """Acquire a cross-worker advisory lock, then run one DR sync pass.

        Guarantees only ONE Gunicorn worker polls the provider / updates rows per
        tick, which prevents the multi-worker deadlock on sms_records seen when
        several workers raced on the same tuples. On SQLite a maintenance_locks
        row is used instead. Skipping returns {'skipped': 'lock'}.
        """
        db = get_db()
        with job_lock(db, DR_LOCK_ID, 'sms_dr_sync') as lock_acquired:
            if not lock_acquired:
                return {'skipped': 'lock'}

            return _sms_dr_sync_impl(triggered_by, backfill=backfill, max_records=max_records)


    @app.route('/api/sms/dr-sync', methods=['POST'])
    @login_required
    @admin_required
    def api_sms_dr_sync():
        """Admin: force a delivery-report reconciliation right now.

        body.backfill=true reconciles every lingering 'sent' record regardless of
        the 72h window (one-time historical backfill); body.max_records caps how
        many records a single run drains so the backlog can be cleared in chunks.
        """
        try:
            data = json_body()
            backfill = bool(data.get('backfill'))
            try:
                max_records = int(data.get('max_records') or 0)
            except (TypeError, ValueError):
                max_records = 0
            result = run_sms_dr_sync(
                triggered_by=f'admin:{session.get("user_id")}',
                backfill=backfill,
                max_records=max_records or None
            )
            invalidate_stats_cache()
            return jsonify(result)
        except Exception as exc:
            return internal_error(exc)


    def recompute_billed_segments_batch(max_records=50000, last_id=0):
        """Re-rate historical sms_records.billed_segments under the CURRENT billing
        rule (Spanish 70-char class only when the text carries Spanish-specific
        glyphs; otherwise plain-Latin/English/Indonesian 160; CJK 70).

        Rows were already GSM-normalized at send time (accent/CJK folded to ASCII),
        so re-rating the stored content moves the old ASCII-Spanish text that the
        former keyword rule had billed at 70 into the 160 class — exactly the
        product decision to "make history follow the new rule".

        Keyset-paginated and idempotent: each call processes up to `max_records`
        rows with id > `last_id`, updates only rows whose stored segments change,
        and returns counters plus the next cursor. The admin endpoint/frontend loop
        drains the whole table in chunks so one HTTP request never blocks for long.
        """
        is_pg = get_db_type() == 'postgres'
        # Raw native cursor: bulk SELECT + executemany bypass the ? -> %s translation
        # and per-row overhead of the Flask wrapper. Placeholders are dialect-native.
        conn = get_db().conn
        conn.rollback()
        cur = conn.cursor()
        ph = '%s' if is_pg else '?'
        try:
            cur.execute(
                f"SELECT id, content, COALESCE(billed_segments,1) AS old_seg, billing_parts "
                f"FROM sms_records WHERE id > {ph} ORDER BY id ASC LIMIT {ph}",
                (last_id, int(max_records))
            )
            rows = cur.fetchall()
            scanned = len(rows)
            attempts = {}
            if rows:
                cur.execute(f"SELECT id,COUNT(*) FROM sms_attempts WHERE id > {ph} AND id <= {ph} "
                            "AND billed_segments>0 GROUP BY id", (last_id, rows[-1][0]))
                attempts = dict(cur.fetchall())
            changes = []
            changed = 0
            old_total = 0
            new_total = 0
            max_id = last_id
            for r in rows:
                rid, content, old_seg = r[0], r[1] or '', r[2] or 1
                new_seg = r[3] if r[3] is not None else sms_billing_segments(content)
                max_id = rid
                old_total += old_seg * attempts.get(rid, 0)
                new_total += new_seg * attempts.get(rid, 0)
                if int(new_seg) != int(old_seg):
                    changes.append((new_seg, rid))
                    changed += 1
            if changes:
                cur.executemany(
                    "UPDATE sms_records SET billed_segments=COALESCE(billing_parts,%s) WHERE id=%s"
                    if is_pg else
                    "UPDATE sms_records SET billed_segments=COALESCE(billing_parts,?) WHERE id=?",
                    changes
                )
            conn.commit()

            # Remaining rows strictly after the current cursor.
            cur.execute(f"SELECT COUNT(*) FROM sms_records WHERE id > {ph}", (max_id,))
            remaining = int(cur.fetchone()[0])
            cur.execute("SELECT COUNT(*) FROM sms_records")
            total_rows = int(cur.fetchone()[0])
            return {
                'scanned': scanned,
                'changed': changed,
                'old_segments_sum': old_total,
                'new_segments_sum': new_total,
                'segments_delta_in_batch': new_total - old_total,
                'next_last_id': max_id if rows else last_id,
                'remaining': remaining,
                'total_rows': total_rows,
                'done': remaining == 0,
            }
        finally:
            try:
                cur.close()
            except Exception:
                pass


    # ---------------------------------------------------------------------------
    # Automatic historical re-rating on startup (P1-4)
    # ---------------------------------------------------------------------------
    # The billing view now charges ONLY real submissions (-2 timeouts etc.). To
    # make history follow the current rule without an admin clicking the manual
    # endpoint, every worker boot drains the recompute loop once and records the
    # rule version it applied. It is strictly idempotent (only rows whose segment
    # count changes are updated), so a re-run changes nothing — amounts stay
    # identical. PG workers serialize via an advisory lock; SQLite is single-
    # process. Skipped entirely when the recorded version already matches.
    BILLING_RULE_VERSION_KEY = 'sms_billing_rule_version'
    BILLING_RULE_VERSION = 'v6-approved-latin-160-spanish-cjk-70'


    def _auto_billing_recompute_once():
        """Run at startup: re-rate history under the current billing rule once.

        Uses system_settings[sms_billing_rule_version] as a fence so N restarts do
        not re-scan a large table every time. The recompute itself is idempotent —
        repeated execution leaves amounts unchanged (only changed rows are
        updated), which the acceptance criteria explicitly require.
        """
        try:
            with app.app_context():
                db = get_db()
                if _setting_get(BILLING_RULE_VERSION_KEY) == BILLING_RULE_VERSION:
                    return
                if db.db_type != 'postgres':
                    deps._drain_billing_recompute()
                    return
                # Session lock survives the per-batch commits. Always release it
                # before returning this connection to the pool, even after a SQL error.
                with advisory_lock(db, 'sms_platform_auto_billing') as acquired:
                    if acquired and _setting_get(BILLING_RULE_VERSION_KEY) != BILLING_RULE_VERSION:
                        deps._drain_billing_recompute()
        except Exception:
            app.logger.exception('auto billing recompute failed')


    def _drain_billing_recompute():
        db = get_db()
        last_id = 0
        while True:
            try:
                res = recompute_billed_segments_batch(max_records=50000, last_id=last_id)
            except Exception:
                db.rollback()
                raise
            if res.get('done'):
                break
            last_id = res.get('next_last_id', last_id)
        _setting_set(BILLING_RULE_VERSION_KEY, BILLING_RULE_VERSION)
        invalidate_stats_cache()
        app.logger.info('Auto SMS billing recompute finished (rule=%s)', BILLING_RULE_VERSION)


    @app.route('/api/sms/recompute-billing', methods=['POST'])
    @login_required
    @admin_required
    def api_sms_recompute_billing():
        """Admin: re-rate historical billed_segments under the current language rule.

        Body: {max_records: int (default 50000, clamped 1..100000), last_id: int}.
        Drain a large table by calling repeatedly with the returned next_last_id
        until done=true. Stats cache is invalidated on every chunk so panels move
        toward the corrected totals as the backfill progresses.
        """
        try:
            data = json_body()
            try:
                max_records = int(data.get('max_records') or 50000)
            except (TypeError, ValueError):
                max_records = 50000
            max_records = max(1, min(100000, max_records))
            try:
                last_id = int(data.get('last_id') or 0)
            except (TypeError, ValueError):
                last_id = 0
            result = recompute_billed_segments_batch(max_records=max_records, last_id=last_id)
            invalidate_stats_cache()
            return jsonify(result)
        except Exception as exc:
            get_db().rollback()
            return internal_error(exc)


    def sms_dr_loop(stop=None):
        """Background worker: reconcile delivery reports every 5 minutes."""
        delay = 20
        while not _job_wait(stop, delay):
            delay = 300
            try:
                with app.app_context():
                    # Only sync against a real provider; simulation has no DR.
                    db = get_db()
                    has_real = db.execute(
                        "SELECT count(*) c FROM sms_api_configs "
                        "WHERE is_active=1 AND coalesce(domain,'')<>'' AND coalesce(spid,'')<>''"
                    ).fetchone()['c']
                    if has_real:
                        run_sms_dr_sync('scheduler')
            except Exception as exc:
                app.logger.warning('[sms-dr] loop error: %s', exc)

    return SimpleNamespace(
        SMS_RETENTION_LOCK_ID=SMS_RETENTION_LOCK_ID,
        run_sms_retention=run_sms_retention,
        sms_retention_loop=sms_retention_loop,
        DR_POLL_WINDOW_HOURS=DR_POLL_WINDOW_HOURS,
        DR_BATCH_LIMIT=DR_BATCH_LIMIT,
        DR_LOCK_ID=DR_LOCK_ID,
        apply_delivery_reports=apply_delivery_reports,
        _poll_sms_receipts=_poll_sms_receipts,
        _sms_dr_sync_impl=_sms_dr_sync_impl,
        run_sms_dr_sync=run_sms_dr_sync,
        api_sms_dr_sync=api_sms_dr_sync,
        recompute_billed_segments_batch=recompute_billed_segments_batch,
        BILLING_RULE_VERSION_KEY=BILLING_RULE_VERSION_KEY,
        BILLING_RULE_VERSION=BILLING_RULE_VERSION,
        _auto_billing_recompute_once=_auto_billing_recompute_once,
        _drain_billing_recompute=_drain_billing_recompute,
        api_sms_recompute_billing=api_sms_recompute_billing,
        sms_dr_loop=sms_dr_loop,
    )
