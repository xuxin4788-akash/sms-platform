from datetime import datetime, timedelta, timezone
from flask import request, jsonify
import os
import json
from types import SimpleNamespace


def install(app, deps, infinity):
    _log_error = deps._log_error
    _voice_invalidate_cdr_cache = infinity._voice_invalidate_cdr_cache
    _voice_server_tz_hours = deps._voice_server_tz_hours
    get_db = deps.get_db
    get_db_type = deps.get_db_type
    get_voice_config = deps.get_voice_config
    infin8linx_get_records = deps.infin8linx_get_records
    log_send = deps.log_send
    normalize_country = deps.normalize_country
    parse_infinity_time = infinity.parse_infinity_time
    resolve_voice_config = deps.resolve_voice_config

    def voice_query_status(call_sid, config=None):
        """Query a call's live status from the provider. Returns dict or None."""
        if not call_sid or call_sid.startswith('SIM'):
            return None
        if config is None:
            config = get_voice_config()
        provider = (config or {}).get('provider', '')
        if provider == 'infin8linx':
            # Infinity exposes no live per-call endpoint; refresh the status by
            # pulling records (App.Sip_Cdr.GetBill) for a window around the call
            # and matching the bill by customuuid (else extnumber+destnumber).
            try:
                db = get_db()
                records = db.execute(
                    "SELECT id, customuuid, provider_uuid, extnumber, initiated_at, phone, country "
                    "FROM voice_records WHERE call_sid=? LIMIT 2", (call_sid,)
                ).fetchall()
                if len(records) != 1:
                    return None
                rec = records[0]
                if not rec['initiated_at']:
                    app.logger.warning('[voice-query-status] no DB record or missing initiated_at for call_sid=%s', call_sid)
                    return None
                vcfg = resolve_voice_config(rec['country'] or None)
                if not vcfg or vcfg.get('provider') != 'infin8linx':
                    return None
                country = normalize_country(rec['country'])
                config_country = normalize_country(vcfg.get('country'))
                if country and config_country and country != config_country:
                    return None
                country = country or config_country
                try:
                    # DB enrolled UTC naive → interpret as UTC, then build the
                    # GetBill window in the OPERATOR's local offset (default +8)
                    # so the ±6h window really covers the call on Infinity's side.
                    t0 = datetime.strptime(str(rec['initiated_at'])[:19], '%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError):
                    return None
                t0_utc = t0.replace(tzinfo=timezone.utc)
                op_tz = timezone(timedelta(hours=_voice_server_tz_hours()))
                t0_op = t0_utc.astimezone(op_tz)
                start = (t0_op - timedelta(hours=6)).strftime('%Y-%m-%d %H:%M:%S')
                end = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(op_tz).strftime('%Y-%m-%d %H:%M:%S')
                bills, total, err = infin8linx_get_records(
                    vcfg, start, end, page=1, perpage=50, syncflag=3,
                    direction=3, callmethod=3,
                    extnumber=str(rec['extnumber'] or ''),
                    customuuid=str(rec['customuuid'] or ''))
                if err or not bills:
                    # 运营商异常（接口报错或未返回任何话单）→ 明确提示，不误报零数据。
                    app.logger.warning('[voice-query-status] provider error/empty for call_sid=%s: %s',
                                       call_sid, (str(err) or 'sin registros')[:200])
                    return None
                cu, pu = _voice_id(rec['customuuid']), _voice_id(rec['provider_uuid'])
                exact = [b for b in bills if (cu and _voice_id(b.get('customuuid')) == cu)
                         or (pu and _voice_id(b.get('uuid')) == pu)]
                if len(exact) > 1:
                    return None
                if exact:
                    bill = exact[0]
                else:
                    # A truncated result cannot establish uniqueness by number.
                    if total and int(total) > len(bills):
                        return None
                    dst = ''.join(c for c in str(rec['phone'] or '') if c.isdigit())[-10:]
                    candidates = []
                    for b in bills:
                        if not dst or str(b.get('extnumber') or '').strip() != str(rec['extnumber'] or ''):
                            continue
                        if not ''.join(c for c in str(b.get('destnumber') or '') if c.isdigit()).endswith(dst):
                            continue
                        when = _voice_bill_time(b)
                        if when and abs(when - t0) <= _VOICE_MATCH_WINDOW:
                            candidates.append(b)
                    if len(candidates) != 1:
                        return None
                    bill = candidates[0]
                # Re-read after network I/O. A concurrent push may already have
                # finalized this call or bound a different operator UUID.
                row, reason = _voice_match_bill(bill, country, 'voice-query-status')
                if row is None or row['id'] != rec['id']:
                    app.logger.warning('[voice-query-status] rejected bill for %s (%s)', rec['id'], reason)
                    return None
                status, duration, _, _, cause = _voice_bill_outcome(row, bill)
                return dict(row=row, bill=bill, country=country, status=status, duration=duration,
                            price=row['price'] or 0, hangupcause=cause, finished_at_utc=_parse_cdr_datetime(bill.get('endtime')))
            except Exception:
                # 程序异常（DB 字段缺失/类型错误等）必须留痕，避免被外层静默吞掉
                # 而表现成"查询不到话单"（P0-02：曾因 SELECT 缺 provider_uuid 导致
                # 两条取回链路同时失效）。
                app.logger.exception('[voice-query-status] program error for call_sid=%s', call_sid)
                return None
        return None


    _VOICE_MATCH_WINDOW = timedelta(minutes=15)


    def _voice_bill_time(bill):
        return (_parse_cdr_datetime(bill.get('starttime')) or _parse_cdr_datetime(bill.get('endtime'))
                or _parse_cdr_datetime(bill.get('answertime')))


    def _voice_id(value):
        value = str(value or '').strip()
        return '' if value.lower() in ('0', '-', 'none', 'null') else value


    def _voice_find_record(customuuid='', provider_uuid='', dest='', ext='', country='',
                           ref_ts_utc=None, log_tag='voice-cdr'):
        """Resolve both identifiers together. Lock the match until the caller commits."""
        db = get_db()
        if db.db_type == 'sqlite' and not db.conn.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        lock = ' FOR UPDATE' if db.db_type == 'postgres' else ''
        select = ("SELECT id, country, customuuid, provider_uuid, extnumber, status, duration, price "
                  "FROM voice_records WHERE ")
        cu, pu = _voice_id(customuuid), _voice_id(provider_uuid)
        cc, ext = normalize_country(country), str(ext or '').strip()
        conditions, args = [], []
        for column, value in (('customuuid', cu), ('provider_uuid', pu)):
            if value:
                conditions.append(column + '=?')
                args.append(value)
        rows = []
        if conditions:
            rows = db.execute(select + ' OR '.join(conditions) + ' ORDER BY id LIMIT 2' + lock, args).fetchall()
        reason = 'customuuid' if cu else 'provider_uuid'
        if not rows:
            # Only a previously unbound operator UUID may be learned by composite
            # matching. An unknown platform ID cannot belong to a different call.
            if cu:
                return None, 'unknown_customuuid'
            digits = ''.join(c for c in str(dest or '') if c.isdigit())
            if not digits or not ext or not ref_ts_utc:
                return None, 'insufficient_identity'
            ref = ref_ts_utc
            window = _VOICE_MATCH_WINDOW
            where = ("phone LIKE ? AND extnumber=? AND initiated_at BETWEEN ? AND ? "
                     "AND status IN ('pending','initiated','ringing','answered')")
            args = ['%' + digits[-10:], ext, _voice_db_dt(ref - window), _voice_db_dt(ref + window)]
            if cc:
                where += ' AND country=?'
                args.append(cc)
            rows = db.execute(select + where + ' ORDER BY id LIMIT 2' + lock, args).fetchall()
            reason = 'dest_ext_time'
        if len(rows) != 1:
            return None, 'ambiguous' if rows else 'none'
        row = rows[0]
        for key, value in (('country', cc), ('extnumber', ext), ('customuuid', cu), ('provider_uuid', pu)):
            stored = str(row[key] or '').strip()
            if value and stored and value != stored:
                app.logger.warning('[%s] %s conflict for record %s', log_tag, key, row['id'])
                return None, key + '_conflict'
        return row, reason


    def _voice_match_bill(bill, country, tag):
        if country and normalize_country(bill.get('country')) not in ('', country):
            return None, 'country_conflict'
        ref = _voice_bill_time(bill)
        return _voice_find_record(bill.get('customuuid'), bill.get('uuid'), bill.get('destnumber'),
                                  bill.get('extnumber'), country, ref, tag)


    def _map_infinity_cdr_status(cdr):
        """Map an Infinity CDR payload to a local voice_records status.

        billsec > 0  -> answered (the agent/customer spoke)
        answertime present but billsec 0 -> ringing then dropped
        otherwise use hangupcause heuristics.
        """
        try:
            billsec = int(cdr.get('billsec') or 0)
        except (TypeError, ValueError):
            billsec = 0
        answer = str(cdr.get('answertime') or '').strip()
        if billsec > 0:
            return 'answered'
        if answer:
            return 'busy'
        # No answer / failed / canceled. Use the official Infinity hangupcause
        # codes when present: 10001 ok / 10002 cancel / 10003 rejected /
        # 10004 carrier failure / 10005 timeout / 10006 busy; keep generic
        # no-answer otherwise.
        try:
            cause = int(cdr.get('hangupcause') or 0)
        except (TypeError, ValueError):
            cause = 0
        if cause == 10002:
            return 'canceled'
        if cause == 10004:
            return 'failed'
        if cause == 10006:
            return 'busy'
        return 'no-answer'


    def _parse_cdr_datetime(value):
        """Parse a callback timestamp into a naive UTC datetime.

        Infinity pushes times in ITS server-local timezone (INFINITY_CDR_TZ_HOURS,
        default +8, may be a Z / +00:00 / T format). ``parse_infinity_time``
        identifies that source tz and converts to UTC; we strip the tzinfo so the
        value binds cleanly to a PostgreSQL TIMESTAMP column (a tz-aware offset
        would raise a psycopg2 error on naive timestamp columns). Returns None
        when the value cannot be parsed.

        Callers must pass the result through ``_voice_db_dt`` before binding to a
        SQL parameter so SQLite receives the canonical 'YYYY-MM-DD HH:MM:SS'
        string while PostgreSQL keeps the native datetime object."""
        dt = parse_infinity_time(value)
        if dt is None:
            return None
        return dt.astimezone(timezone.utc).replace(tzinfo=None)


    def _voice_db_dt(value):
        """Adapt a naive UTC datetime (or None) to the active DB's parameter type.

        PostgreSQL: keep the datetime object (TIMESTAMP column, no implicit cast
        needed). SQLite: canonical 'YYYY-MM-DD HH:MM:SS' string, matching the
        storage format used by every other writer so string comparisons and the
        display converter (``_utc_to_ve``) keep working."""
        if value is None:
            return None
        if get_db_type() == 'postgres':
            return value
        return value.strftime('%Y-%m-%d %H:%M:%S')


    def _voice_bill_outcome(row, bill):
        """Missing talk time is not a zero-second call."""
        try:
            seconds = int(str(bill.get('billsec')).strip())
        except (ValueError, TypeError):
            seconds = -1
        terminal = row['status'] in ('completed', 'failed', 'no-answer', 'busy', 'canceled')
        status, duration = row['status'], row['duration'] or 0
        # A zero without either a hangup cause or an end time can also be a
        # placeholder. Never turn a partial event into an irreversible no-answer.
        try:
            cause = int(bill.get('hangupcause') or 0)
        except (TypeError, ValueError):
            cause = 0
        incomplete = seconds < 0 or (seconds == 0 and not cause and not _parse_cdr_datetime(bill.get('endtime')))
        if not terminal and not incomplete:
            status = 'completed' if seconds else _map_infinity_cdr_status(bill)
            duration = seconds
        return status, duration, terminal, incomplete, cause


    def _voice_save_bill(row, bill, country, *, callback):
        """Merge a bill into a locked row, preserving confirmed terminal fields."""
        db = get_db()
        status, duration, terminal, incomplete, cause = _voice_bill_outcome(row, bill)
        updates, args = [], []
        if not terminal and not incomplete:
            updates.extend(['status=?', 'duration=?'])
            args.extend([status, duration])
        updates.extend([
            "provider_uuid=COALESCE(NULLIF(provider_uuid, ''), NULLIF(?, ''))",
            "record_file=COALESCE(NULLIF(record_file, ''), NULLIF(?, ''))",
            "answer_at=COALESCE(answer_at, ?)", "finished_at=COALESCE(finished_at, ?)",
        ])
        args.extend([_voice_id(bill.get('uuid')), str(bill.get('recordfilename') or '').strip(),
                     _voice_db_dt(_parse_cdr_datetime(bill.get('answertime'))),
                     _voice_db_dt(_parse_cdr_datetime(bill.get('endtime')))])
        if not incomplete:
            updates.append("hangupcause=COALESCE(NULLIF(hangupcause, 0), NULLIF(?, 0), 0)")
            args.append(cause)
        if callback:
            updates.append('callback_received_at=?')
            args.append(_voice_db_dt(datetime.utcnow()))
        if country and not row['country']:
            updates.append('country=?')
            args.append(country)
        db.execute("UPDATE voice_records SET " + ', '.join(updates) + " WHERE id=?", args + [row['id']])
        db.commit()
        country = country or row['country'] or ''
        _voice_invalidate_cdr_cache(country or None)
        result = dict(id=row['id'], status=status, duration=duration, country=country,
                      deduped=terminal, incomplete=incomplete)
        if callback:
            try:
                log_send('voice_cdr', json.dumps(result), 'success')
            except Exception:
                app.logger.exception('[voice-cdr] audit failed')
        return result


    @app.route('/api/voice/cdr', methods=['POST'])
    def voice_cdr_callback():
        """CDR/callback endpoint called by Infinity when a call ends.

        Public (no login): Infinity servers push JSON here. We correlate via
        ``customuuid`` (sent on MakeCall) and fall back to destnumber + ext +
        recent initiated record. Updates status, durations and recording file.
        """
        cdr = request.get_json(silent=True) or request.form.to_dict() or {}
        app.logger.warning('[voice-cdr] received raw: %s', json.dumps(cdr, ensure_ascii=False)[:1200])
        # The official Infinity callback protocol has no signature. As optional
        # hardening, operators set INFINITY_CALLBACK_IPS (comma separated) to the
        # provider's known egress IPs; empty = allow any source (official default).
        _allow_ips = {s.strip() for s in os.environ.get('INFINITY_CALLBACK_IPS', '').split(',') if s.strip()}
        if _allow_ips:
            _peer = (request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
                     or (request.remote_addr or ''))
            if _peer not in _allow_ips:
                app.logger.warning('[voice-cdr] rejected callback from %s (not in allow-list)', _peer)
                return jsonify({'ok': False, 'error': 'forbidden'}), 403
        try:
            # Defensive: Infin8linx also offers a real-time STATUS callback
            # (ring/answer/hangup, docs page e3698) that carries NO CDR fields.
            # If an operator accidentally points that URL here, ignore it instead
            # of overwriting the pending record (which would turn the later final
            # CDR push into a no-op dedup and lose the bill). Only the final CDR
            # push (docs page 36660) is consumed here.
            _st = str(cdr.get('status') or '').strip().lower() if isinstance(cdr, dict) else ''
            _cdr_like = isinstance(cdr, dict) and any(
                k in cdr for k in ('billsec', 'hangupcause', 'answertime', 'endtime', 'recordfilename')
            )
            if _st in ('ring', 'answer', 'hangup') and not _cdr_like:
                app.logger.warning('[voice-cdr] ignoring realtime status callback (status=%s)', _st)
                return jsonify({'ok': True, 'matched': False, 'kind': 'status_callback', 'ignored': True}), 200
            # Per-country callback address: the provider configures a different URL
            # per Infinity account (?country=mx|co|pe|ar).
            cb_country = normalize_country(
                request.args.get('country', '')
                or (cdr.get('country') if isinstance(cdr, dict) else '')
                or (request.form.get('country', '') if request.form else '')
            )
            row, reason = _voice_match_bill(cdr, cb_country, 'voice-cdr')
            if row is None:
                app.logger.warning('[voice-cdr] unmatched: %s', reason)
                return jsonify({'ok': True, 'matched': False, 'reason': reason}), 200
            result = _voice_save_bill(row, cdr, cb_country, callback=True)
            return jsonify(ok=True, matched=True, **result), 200
        except Exception as exc:
            # Always 200 so Infinity does not retry-storm; log the error instead.
            return jsonify(ok=False, error='Error interno del servidor', error_id=_log_error(exc)), 200


    @app.route('/api/voice/cdr/status', methods=['POST'])
    def voice_cdr_status_callback():
        """Realtime STATUS callback — Infinity docs page e3698 (ring/answer/hangup).

        Consumed for live UX: advances the record's intermediate state
        (initiated → ringing → answered) or marks it ``pending`` when Infinity
        reports hangup but the final CDR has not arrived yet. The realtime packet
        carries NO billing fields (no billsec/answertime/endtime/hangupcause), so
        this endpoint NEVER writes terminal status, duration, answer_at,
        finished_at or hangupcause — those come exclusively from the final CDR
        push (/api/voice/cdr, docs page 36660). Terminal records are left
        untouched (deduped). Public (no login), same optional
        INFINITY_CALLBACK_IPS allow-list as the CDR endpoint.
        """
        st = request.get_json(silent=True) or request.form.to_dict() or {}
        app.logger.warning('[voice-cdr-status] received raw: %s',
                           json.dumps(st, ensure_ascii=False)[:800])
        _allow_ips = {s.strip() for s in os.environ.get('INFINITY_CALLBACK_IPS', '').split(',') if s.strip()}
        if _allow_ips:
            _peer = (request.headers.get('X-Forwarded-For', '').split(',')[0].strip()
                     or (request.remote_addr or ''))
            if _peer not in _allow_ips:
                app.logger.warning('[voice-cdr-status] rejected callback from %s', _peer)
                return jsonify({'ok': False, 'error': 'forbidden'}), 403
        try:
            cb_country = normalize_country(
                request.args.get('country', '')
                or (st.get('country') if isinstance(st, dict) else '')
                or (request.form.get('country', '') if request.form else '')
            )
            if cb_country and normalize_country(st.get('country')) not in ('', cb_country):
                return jsonify(ok=True, matched=False, reason='country_conflict'), 200
            cust = _voice_id(st.get('customuuid'))
            provider_uuid = _voice_id(st.get('uuid'))
            # Official e3698 field: callee = the dialed destination; extnumber = ext.
            dest = ''.join(ch for ch in str(st.get('callee') or '') if ch.isdigit())
            ext = str(st.get('extnumber') or '').strip()
            raw_status = str(st.get('status') or '').strip().lower()
            if raw_status not in ('ring', 'answer', 'hangup'):
                app.logger.warning('[voice-cdr-status] unknown status %r (ignored)', raw_status)
                return jsonify({'ok': True, 'matched': False, 'kind': 'status_callback',
                                'ignored': True, 'reason': 'unknown_status'}), 200
            new_status = {'ring': 'ringing', 'answer': 'answered', 'hangup': 'pending'}[raw_status]
            # Intermediate-state ladder; a realtime event may never move a record
            # backwards (late ring after answer/hangup, answer after hangup, ...).
            _ORDER = {'initiated': 0, 'ringing': 1, 'answered': 2, 'pending': 3}

            db = get_db()
            # The realtime packet carries starttime (operator local, +8 default) →
            # same parse chain as the CDR; used as the call-time window anchor so a
            # late/duplicate realtime event can never drift onto another identical
            # dest+ext call (review P0-03).
            _start_utc = _parse_cdr_datetime(st.get('starttime'))
            row, _reason = _voice_find_record(
                customuuid=cust,
                provider_uuid=provider_uuid,
                dest=dest,
                ext=ext,
                country=cb_country,
                ref_ts_utc=_start_utc,
                log_tag='voice-cdr-status')
            if row is None:
                app.logger.warning('[voice-cdr-status] no unique record for %s (country=%s, reason=%s)',
                                   cust or provider_uuid or dest, cb_country or '-', _reason)
                return jsonify({'ok': True, 'matched': False, 'country': cb_country or ''}), 200

            rid = row['id']
            current = row['status'] or ''
            if current in ('completed', 'failed', 'no-answer', 'busy', 'canceled'):
                return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                                'deduped': True, 'ignored': True}), 200
            if current == new_status:
                return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                                'unchanged': True}), 200
            if _ORDER.get(new_status, -1) < _ORDER.get(current, 99):
                # Late/out-of-order realtime event — keep the more advanced state.
                return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': current,
                                'ignored': True, 'reason': 'out_of_order'}), 200
            db.execute("UPDATE voice_records SET status=?, "
                       "provider_uuid=COALESCE(NULLIF(provider_uuid, ''), NULLIF(?, '')), "
                       "country=COALESCE(NULLIF(country, ''), ?) WHERE id=?",
                       (new_status, provider_uuid, cb_country, rid))
            db.commit()
            try:
                log_send('voice_cdr_status', json.dumps({'id': rid, 'status': new_status,
                                                         'uuid': provider_uuid,
                                                         'country': cb_country}, ensure_ascii=False), 'success')
            except Exception:
                pass
            return jsonify({'ok': True, 'matched': True, 'id': rid, 'status': new_status,
                            'country': cb_country or ''}), 200
        except Exception as exc:
            return jsonify(ok=False, error='Error interno del servidor', error_id=_log_error(exc)), 200

    return SimpleNamespace(
        voice_query_status=voice_query_status,
        _VOICE_MATCH_WINDOW=_VOICE_MATCH_WINDOW,
        _voice_bill_time=_voice_bill_time,
        _voice_id=_voice_id,
        _voice_find_record=_voice_find_record,
        _voice_match_bill=_voice_match_bill,
        _map_infinity_cdr_status=_map_infinity_cdr_status,
        _parse_cdr_datetime=_parse_cdr_datetime,
        _voice_db_dt=_voice_db_dt,
        _voice_bill_outcome=_voice_bill_outcome,
        _voice_save_bill=_voice_save_bill,
        voice_cdr_callback=voice_cdr_callback,
        voice_cdr_status_callback=voice_cdr_status_callback,
    )
