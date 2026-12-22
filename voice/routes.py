from datetime import datetime, timedelta
from flask import g, request, jsonify
from core.http_utils import json_body, date_range_params, pagination_params
from database import provider_secrets
import time
import json
import re
import access_policy
import work_watch
import business_policy
import infinity_archive
from types import SimpleNamespace


def install(app, deps, callbacks, extensions, infinity):
    COUNTRY_LABELS = deps.COUNTRY_LABELS
    VOICE_STATUS_LABELS = infinity.VOICE_STATUS_LABELS
    _INFIN_TOKEN_CACHE = infinity._INFIN_TOKEN_CACHE
    _VOICE_CDR_DIR_LABEL = infinity._VOICE_CDR_DIR_LABEL
    _VOICE_CDR_HANGUP_LABEL = infinity._VOICE_CDR_HANGUP_LABEL
    _VOICE_CDR_MAX_ROWS = infinity._VOICE_CDR_MAX_ROWS
    _VOICE_CDR_METHOD_LABEL = infinity._VOICE_CDR_METHOD_LABEL
    _infinity_ready = infinity._infinity_ready
    _infinity_walk_records = deps._infinity_walk_records
    _is_group_lead = deps._is_group_lead
    _log_error = deps._log_error
    _normalize_extnumber = extensions._normalize_extnumber
    _parse_cdr_datetime = callbacks._parse_cdr_datetime
    _persist_voice_scheme_and_token = infinity._persist_voice_scheme_and_token
    _real_infin8linx_rows = deps._real_infin8linx_rows
    _role_menu = deps._role_menu
    _routed_recipients = deps._routed_recipients
    _scope_where = deps._scope_where
    _scope_where_unnamed = deps._scope_where_unnamed
    _utc_to_ve = infinity._utc_to_ve
    _voice_cdr_csv = infinity._voice_cdr_csv
    _voice_cdr_window = infinity._voice_cdr_window
    _voice_cfg_to_dict = infinity._voice_cfg_to_dict
    _voice_espera_seg = infinity._voice_espera_seg
    _voice_probe_host = infinity._voice_probe_host
    _voice_save_bill = callbacks._voice_save_bill
    _voice_server_tz_hours = deps._voice_server_tz_hours
    _voice_ts_to_ve = infinity._voice_ts_to_ve
    admin_required = deps.admin_required
    apply_template_vars = deps.apply_template_vars
    build_contact_template_cache = deps.build_contact_template_cache
    get_db = deps.get_db
    get_voice_config = deps.get_voice_config
    infin8linx_get_record_url = deps.infin8linx_get_record_url
    infin8linx_get_records = deps.infin8linx_get_records
    infin8linx_hangup = deps.infin8linx_hangup
    is_voice_configured = infinity.is_voice_configured
    list_voice_configs = infinity.list_voice_configs
    log_send = deps.log_send
    login_required = deps.login_required
    normalize_country = deps.normalize_country
    resolve_voice_config = deps.resolve_voice_config
    tz_date_expr = deps.tz_date_expr
    voice_cdr_countries = infinity.voice_cdr_countries
    voice_filter_bounds = infinity.voice_filter_bounds
    voice_place_call = deps.voice_place_call
    voice_query_status = callbacks.voice_query_status

    def _voice_cdr_require_infinity(country=None):
        """Resolve the Infinity voice config backing the public CDR pages.

        When `country` (mx/co/pe) is given, that country's config is required.
        Without a country (or when it's empty/invalid) the FIRST *real* Infinity
        config is preferred — a fully-credentialed active `infin8linx` row — over
        a generic active row, so a simulation/placeholder config (e.g. Mexico)
        never shadows the actual carrier (e.g. Peru). Returns (cfg, err, code)."""
        cc = normalize_country(country)
        cfg = None
        if cc:
            cfg = get_voice_config(cc)
        else:
            rows = _real_infin8linx_rows()
            cfg = _voice_cfg_to_dict(rows[0]) if rows else get_voice_config(None)
        if not cfg or cfg.get('provider') != 'infin8linx':
            return None, jsonify({'error': 'No hay configuracion Infinity activa (voice)'}), 400
        return cfg, None, None


    def _cdr_report_dates():
        """All three Infinity reports default to the current Venezuela calendar day."""
        datetime = deps.clock()
        today = (datetime.utcnow() - timedelta(hours=4)).date()
        start = (request.args.get('date_from') or '').strip() or today.isoformat()
        end = (request.args.get('date_to') or '').strip() or today.isoformat()
        return start, end, today.isoformat()


    @app.route('/api/admin/voice/cdr', methods=['GET'])
    @app.route('/api/admin/voice/extension-stats', methods=['GET'])
    @admin_required
    def admin_voice_report():
        report = voice_cdr_export if request.path.endswith('/cdr') else voice_extension_stats
        response = app.make_response(report(include_accounts=True))
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    @app.get('/api/agent/voice/<report>')
    @login_required
    def agent_voice(report):
        if g.user['role'] not in ('data_agent','trainer'):
            return jsonify(error='Acceso denegado'), 403
        if _is_group_lead(g.user['id']) and 'voice-cdr' not in _role_menu('group-lead'):
            return jsonify(error='Acceso denegado'), 403
        members = access_policy.voice_members(get_db(), g.user['id'])
        team = g.user['team_creator_id']
        member = request.args.get('account_id','').strip()
        if (not members or request.args.get('team_id','').strip() not in ('',str(team))
                or (member and member not in members)):
            return jsonify(error='Sin autorización'), 403
        selected = [members[member]] if member else list(members.values())
        g.agent_members = members
        g.agent_csv = (business_policy.allowed(business_policy.load(get_db(),team),'export')
                       and all(m['csv'] for m in selected))
        if 'export' in request.args and not g.agent_csv:
            return jsonify(error='Exportación no autorizada'), 403
        if report == 'cdr-recording':
            cfg, error, code = deps._voice_cdr_require_infinity(request.args.get('country'))
            if error is not None:
                return error, code
            row = get_db().execute("""SELECT raw_json,account_id FROM infinity_cdr
            WHERE source=? AND country=? AND call_key=? AND team_id=? AND binding='matched'
              AND TRIM(COALESCE(account_name,''))<>'' AND TRIM(COALESCE(team_name,''))<>''""",
                (infinity_archive.source(cfg),cfg['country'],request.args.get('record',''),team)).fetchone()
            if not row or not members.get(str(row['account_id']),{}).get('audio'):
                return jsonify(error='Grabación no disponible'), 404
            record = json.loads(row['raw_json']).get('recordfilename')
            if not record or not _infinity_ready(cfg):
                return jsonify(error='Grabación no disponible'), 404
            url, err = infin8linx_get_record_url(cfg, record)
            if err or not url:
                return jsonify(error='Proveedor no disponible'), 502
            return jsonify(url=url)
        handler = {'cdr':voice_cdr_export,'extension-stats':voice_extension_stats,
                   'extension-summary':voice_extension_summary}.get(report)
        if not handler:
            return jsonify(error='Informe no disponible'), 404
        return handler(include_accounts=True)


    def _voice_report_bills(cfg, lo, hi, ext, include_accounts):
        """One source per query. Never combine live and archived rows or trust provider labels."""
        db = get_db()
        progress = db.execute('SELECT 1 FROM infinity_progress LIMIT 1').fetchone()
        start = datetime.fromisoformat(lo) + timedelta(hours=4)
        end = datetime.fromisoformat(hi) + timedelta(hours=4, seconds=1)
        if progress:
            if not _infinity_ready(cfg):
                return [], 'Infinity 未启用或配置不完整', {}
            src = infinity_archive.source(cfg)
            today = (infinity_archive.utcnow() - timedelta(hours=4)).date().isoformat()
            current_window = lo[:10] <= today <= hi[:10]
            p = db.execute('SELECT first_start,through_utc FROM infinity_progress WHERE source=?',(src,)).fetchone()
            if not p or p['through_utc'] == p['first_start']:
                if current_window:
                    g.report_country, g.archive_gap = cfg['country'], True
                return [], '该国家尚未成功同步，请检查 Infinity 授权和同步任务', {}
            first = datetime.fromisoformat(str(p['first_start']))
            until = datetime.fromisoformat(str(p['through_utc']))
            if start < first < end:
                return [], '查询跨越归档起点，请按委内瑞拉时间 %s 分开查询' % _utc_to_ve(first), {}
            if start >= until:
                if current_window:
                    g.report_country, g.archive_gap = cfg['country'], True
                return [], '尚未同步到所选时间，归档截止 %s（委内瑞拉时间）' % _utc_to_ve(until), {}
            if start >= first:
                args = [src, cfg['country'], infinity_archive.stamp(start), infinity_archive.stamp(min(end,until))]
                sql = """SELECT call_key,started_at,raw_json,binding,account_id,account_name,team_id,team_name
                     FROM infinity_cdr WHERE source=? AND country=? AND started_at>=? AND started_at<?"""
                members = getattr(g,'agent_members',None)
                if members is not None:
                    sql += """ AND binding='matched' AND team_id=? AND TRIM(COALESCE(account_name,''))<>''
                       AND TRIM(COALESCE(team_name,''))<>'' AND account_id IN (SELECT m.id """ + access_policy.AGENT_SCOPE + " AND a.capability='read_voice')"
                    args.extend([g.user['team_creator_id'],g.user['id']])
                if ext:
                    sql += ' AND extension=?'
                    args.append(_normalize_extnumber(ext).lower())
                sql += ' ORDER BY started_at DESC,call_key LIMIT ?'
                records = db.execute(sql,args+[_VOICE_CDR_MAX_ROWS+1]).fetchall()
                if len(records)>_VOICE_CDR_MAX_ROWS:
                    return [], '归档结果超过 50000 条，请缩小时间范围', {}
                if current_window:
                    g.report_country = cfg['country']
                def archived():
                    for r in records:
                        owner = (r['binding'],r['account_id'],r['account_name'],r['team_id'],r['team_name'])
                        bill = json.loads(r['raw_json'])
                        if members is not None:
                            rights = members.get(str(r['account_id']))
                            if not rights:
                                continue
                            bill['recordfilename'] = (r['call_key'] if rights['audio'] and bill.get('recordfilename')
                                                      and 'export' not in request.args else '')
                            bill['customuuid'] = ''
                        yield bill, _utc_to_ve(r['started_at']), owner if include_accounts else ()
                return archived(), None, dict(total=len(records),fetched=len(records),source='archive',
                                             until=_utc_to_ve(until),partial=end>until)
        if hasattr(g,'agent_members'):
            return [], 'Sin archivo de Infinity para el período seleccionado', {}
        # For dates entirely before collection began, keep GetBill available without guessing owners.
        w_start,w_end = _voice_cdr_window(lo, hi)
        bills,err,meta = _infinity_walk_records(cfg,w_start,w_end,extnumber=ext,
            force_refresh=request.args.get('refresh') in ('1','true','yes'))
        lookup = infinity_archive.binding_lookup(db,start,end) if include_accounts and not progress else None

        def live_rows():
            for bill in bills or []:
                if not bill:
                    continue
                owner = ('unknown',None,None,None,None) if include_accounts else ()
                if lookup and normalize_country(str(bill.get('country') or '')) in ('',cfg['country']):
                    owner = lookup(cfg['country'], _normalize_extnumber(bill.get('extnumber')).lower(),
                                   _parse_cdr_datetime(bill.get('starttime')))
                yield bill, _voice_ts_to_ve(bill.get('starttime')), owner
        return live_rows(),err,dict(meta or {},source='historical' if progress else 'live')


    def _voice_owner_fields(owner):
        return dict(zip(('binding','account_id','account','team_id','team'),owner))


    def _voice_account_label(row):
        return row['account'] or {'unknown':'无历史快照','conflict':'绑定冲突'}.get(row['binding'],'未匹配')


    def _filter_voice_accounts(rows):
        """Build choices before pagination. Narrow employees by team, then filter rows."""
        team = request.args.get('team_id', '').strip()
        account = request.args.get('account_id', '').strip()
        teams, accounts, selected = {}, {}, []
        for row in rows:
            tid = str(row['team_id'] or 'none')
            uid = str(row['account_id'] or row['binding'])
            teams[tid] = row['team'] or '无所属团队'
            if team and team != tid:
                continue
            accounts[uid] = _voice_account_label(row)
            if not account or account == uid:
                selected.append(row)
        if hasattr(g,'agent_members'):
            for uid, info in g.agent_members.items():
                teams.setdefault(str(info['team_id']),info['team'])
                accounts.setdefault(uid,info['username'])
            return selected, dict(teams=teams, accounts=accounts, can_export=g.agent_csv)
        return selected, {'teams': teams, 'accounts': accounts}


    def _append_voice_accounts_csv(headers, out, rows, meta):
        def cell(value):
            return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value

        headers[2:2] = (['所属团队（当前）', '员工账户（当前）'] if meta['source']=='live' else ['所属团队（通话时）','员工账户（通话时）'])
        for values, row in zip(out, rows):
            account = _voice_account_label(row)
            values[2:2] = [cell(row['team'] or '—'), cell(account)]


    @app.route('/api/voice/cdr', methods=['GET'])
    @login_required
    def voice_cdr_export(include_accounts=False):
        """话单明细（CDR，优先读取 Infinity 归档）：GET /api/voice/cdr
        Params: date_from/date_to (YYYY-MM-DD, default today in Venezuela), ext (分机过滤),
        country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
        page/per_page (JSON 分页), export=1 → 与 Infinity 后台话单同格式 CSV.
        登录后只读——仍要求已配置 Infinity 语音 API 才返回数据."""
        cfg, err_resp, err_code = deps._voice_cdr_require_infinity(request.args.get('country'))
        if err_resp is not None:
            return err_resp, err_code
        country = normalize_country(cfg.get('country'))
        requested = normalize_country(request.args.get('country'))
        if not country or (request.args.get('country') and requested != country):
            return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
        date_from, date_to, _ve_today = _cdr_report_dates()
        try:
            _from_k, _to_k = voice_filter_bounds(date_from, date_to)
        except ValueError:
            return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
        ext = (request.args.get('ext') or '').strip()
        dest = (request.args.get('dest') or '').strip()
        answered = (request.args.get('answered') or '').strip()  # si/no/'' = all
        direccion_filter = (request.args.get('direccion') or '').strip()  # 1/2/'' = all
        metodo_filter = (request.args.get('metodo') or '').strip()  # 1..6/'' = all
        bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
        if err:
            return jsonify({'error': err}), 502
        rows = []
        for b, ve_start, owner in bills:
            # Convert Infinity server-local times to Venezuela local, and keep
            # only records whose Venezuela timestamp falls in the requested range
            # (the server window was converted from VE so it covers the same span).
            ve_inicio = ve_start
            if not (_from_k <= ve_inicio[:19] <= _to_k):
                continue
            if dest and dest not in str(b.get('destnumber') or ''):
                continue
            es_contestada = bool(str(b.get('answertime') or '').strip())
            if answered == 'si' and not es_contestada:
                continue
            if answered == 'no' and es_contestada:
                continue
            if direccion_filter and str(b.get('direction') or '') != direccion_filter:
                continue
            if metodo_filter and str(b.get('callmethod') or '') != metodo_filter:
                continue
            rows.append({
                **_voice_owner_fields(owner),
                'empresa': str(b.get('companycode') or '') or (cfg.get('name') or ''),
                'extension': str(b.get('extnumber') or ''),
                'caller': str(b.get('disnumber') or ''),
                'destinatario': str(b.get('destnumber') or ''),
                'inicio': ve_inicio,
                'respuesta': _voice_ts_to_ve(b.get('answertime')),
                'fin': _voice_ts_to_ve(b.get('endtime')),
                'espera_seg': _voice_espera_seg(b),
                'duracion_seg': int(b.get('billsec') or 0),
                'direccion': b.get('direction'),
                'cuelga': b.get('hangupdirection'),
                'metodo': b.get('callmethod'),
                'grabacion': str(b.get('recordfilename') or ''),
                'customuuid': str(b.get('customuuid') or ''),
            })
        # 呼叫时间默认倒序（最新通话在最上）
        rows.sort(key=lambda r: r['inicio'], reverse=True)
        extra = {}
        if include_accounts:
            rows, extra = _filter_voice_accounts(rows)
        elif g.user['role'] == 'team_admin':
            extra['can_export'] = business_policy.allowed(business_policy.load(get_db(), g.user['id']), 'export')
        if request.args.get('export') in ('1', 'true', 'True'):
            def _hhmmss(s):
                s = int(s or 0)
                return '%02d:%02d:%02d' % (s // 3600, (s % 3600) // 60, s % 60)
            headers = ['公司名', '分机号码', '主叫号码', '被叫号码', '呼叫时间', '应答时间',
                       '结束时间', '等待时长', '通话时长', '呼叫方向', '挂机方向', '呼叫类型',
                       '客户端ip', '服务端ip', '录音文件', '关联ID(customuuid)']
            out = []
            for r in rows:
                out.append([
                    r['empresa'], r['extension'], r['caller'], r['destinatario'],
                    r['inicio'], r['respuesta'], r['fin'],
                    _hhmmss(r['espera_seg']), _hhmmss(r['duracion_seg']),
                    _VOICE_CDR_DIR_LABEL.get(str(r['direccion']), str(r['direccion'] or '')),
                    _VOICE_CDR_HANGUP_LABEL.get(str(r['cuelga']), ''),
                    _VOICE_CDR_METHOD_LABEL.get(str(r['metodo']), str(r['metodo'] or '')),
                    '', '', r['grabacion'], r['customuuid'],
                ])
            if include_accounts:
                _append_voice_accounts_csv(headers, out, rows, cdr_meta)
            return _voice_cdr_csv('cdr_voice_%s_%s.csv' % (date_from, date_to), headers, out,
                                  cdr_meta)
        per_page = min(max(request.args.get('per_page', 50, type=int) or 50, 1), 500)
        page = max(request.args.get('page', 1, type=int) or 1, 1)
        start_i = (page - 1) * per_page
        return jsonify({
            'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
            'country': cfg.get('country') or '',
            'countries': voice_cdr_countries(), **extra,
            'total': len(rows), 'page': page, 'per_page': per_page,
            'records': rows[start_i:start_i + per_page],
            # 截断提示：运营商总记录数 / 实际拉取数（翻页时可能超过 5 万条上限）
            'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
            'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
            'fetched': cdr_meta.get('fetched', len(rows)),
            'truncated': cdr_meta.get('truncated', False),
        })


    @app.route('/api/voice/extension-stats', methods=['GET'])
    @login_required
    def voice_extension_stats(include_accounts=False):
        """分机话务统计（按 日期+分机 分组，优先读取 Infinity 归档）：
        GET /api/voice/extension-stats
        Params: date_from/date_to (YYYY-MM-DD, default today in Venezuela), ext 过滤,
        country (mx/co/pe — 按国家选真实 Infinity 配置，缺省自动挑第一个真实配置),
        export=1 → 与 Infinity 后台分机统计同格式 CSV.
        登录后只读——仍要求已配置 Infinity 语音 API 才返回数据."""
        cfg, err_resp, err_code = deps._voice_cdr_require_infinity(request.args.get('country'))
        if err_resp is not None:
            return err_resp, err_code
        country = normalize_country(cfg.get('country'))
        requested = normalize_country(request.args.get('country'))
        if not country or (request.args.get('country') and requested != country):
            return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
        date_from, date_to, _ve_today = _cdr_report_dates()
        try:
            _from_k, _to_k = voice_filter_bounds(date_from, date_to)
        except ValueError:
            return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
        ext = (request.args.get('ext') or '').strip()
        bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
        if err:
            return jsonify({'error': err}), 502
        from collections import defaultdict
        agg = defaultdict(lambda: {'total': 0, 'contestadas': 0, 'seg': 0})
        for b, ve_start, owner in bills:
            # Keep only records whose Venezuela timestamp is inside the range.
            if not (_from_k <= ve_start[:19] <= _to_k):
                continue
            key = (ve_start[:10] or date_from, str(b.get('extnumber') or ''), owner)
            agg[key]['total'] += 1
            if str(b.get('answertime') or '').strip():
                agg[key]['contestadas'] += 1
            agg[key]['seg'] += int(b.get('billsec') or 0)
        rows = [{
            'fecha': k[0], 'extension': k[1], **_voice_owner_fields(k[2]),
            'total': v['total'], 'contestadas': v['contestadas'],
            'no_contestadas': v['total'] - v['contestadas'],
            'tasa': round(v['contestadas'] * 100.0 / v['total'], 2) if v['total'] else 0,
            'duracion_total_seg': v['seg'],
        } for k, v in sorted(agg.items())]
        extra = {}
        if include_accounts:
            rows, extra = _filter_voice_accounts(rows)
        elif g.user['role'] == 'team_admin':
            extra['can_export'] = business_policy.allowed(business_policy.load(get_db(), g.user['id']), 'export')
        if request.args.get('export') in ('1', 'true', 'True'):
            headers = ['日期', '分机号码', '总呼叫次数', '接通次数', '未接通次数',
                       '接通率', '总通话时长(秒)']
            out = [[r['fecha'], r['extension'], r['total'], r['contestadas'],
                    r['no_contestadas'], '%.2f%%' % r['tasa'], r['duracion_total_seg']]
                   for r in rows]
            if include_accounts:
                _append_voice_accounts_csv(headers, out, rows, cdr_meta)
            return _voice_cdr_csv('estadisticas_extensiones_%s_%s.csv' % (date_from, date_to),
                                  headers, out, cdr_meta)
        return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                        'country': cfg.get('country') or '',
                        'countries': voice_cdr_countries(), **extra,
                        'total': len(rows), 'rows': rows,
                        'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
                        'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
                        'fetched': cdr_meta.get('fetched', len(rows)),
                        'truncated': cdr_meta.get('truncated', False)})


    @app.route('/api/admin/voice/extension-summary', methods=['GET'])
    @admin_required
    def admin_voice_extension_summary():
        response = app.make_response(voice_extension_summary(include_accounts=True))
        response.headers['Cache-Control'] = 'private, no-store'
        return response


    @app.route('/api/voice/extension-summary', methods=['GET'])
    @login_required
    def voice_extension_summary(include_accounts=False):
        """话单分机汇总（Extensiones · 复现 Infinity 分机管理表）：GET /api/voice/extension-summary
        Params: country (mx/co/pe), date_from/date_to (YYYY-MM-DD, default today in Venezuela),
        ext filter. 登录后只读——仍要求已配置 Infinity 语音 API.
        从 CDR 聚合每个分机（号码维度）：total/contestadas/no_contestadas/tasa/
        duracion_total_seg, today_total/today_contestadas (今日=VE 日历日),
        last_active (VE 本地最近一次通话时间), recorded_count (有录音文件的话单数).
        这与 Infinity 后台的"注册状态/分机密码/注册节点"不同——那些是本机私有
        状态无法经 API 获取，这里用"话单活跃度"近似（今日/近7天有呼叫=活跃）。"""
        cfg, err_resp, err_code = deps._voice_cdr_require_infinity(request.args.get('country'))
        if err_resp is not None:
            return err_resp, err_code
        country = normalize_country(cfg.get('country'))
        requested = normalize_country(request.args.get('country'))
        if not country or (request.args.get('country') and requested != country):
            return jsonify({'error': 'No hay configuracion Infinity para este pais'}), 400
        date_from, date_to, _ve_today = _cdr_report_dates()
        try:
            _from_k, _to_k = voice_filter_bounds(date_from, date_to)
        except ValueError:
            return jsonify({'error': 'Formato de fecha/hora invalido (YYYY-MM-DD [HH:MM:SS])'}), 400
        ext = (request.args.get('ext') or '').strip()
        bills, err, cdr_meta = _voice_report_bills(cfg, _from_k, _to_k, ext, include_accounts)
        if err:
            return jsonify({'error': err}), 502
        from collections import defaultdict
        agg = defaultdict(lambda: {
            'total': 0, 'contestadas': 0, 'seg': 0, 'recorded': 0,
            'today_total': 0, 'today_answered': 0, 'last_active': '',
        })
        for b, ve_start, owner in bills:
            if not (_from_k <= ve_start[:19] <= _to_k):
                continue
            extnum = str(b.get('extnumber') or '')
            a = agg[extnum, owner]
            a['total'] += 1
            answered_now = bool(str(b.get('answertime') or '').strip())
            if answered_now:
                a['contestadas'] += 1
            a['seg'] += int(b.get('billsec') or 0)
            if str(b.get('recordfilename') or '').strip():
                a['recorded'] += 1
            if ve_start[:10] == _ve_today:
                a['today_total'] += 1
                if answered_now:
                    a['today_answered'] += 1
            if ve_start and ve_start > a['last_active']:
                a['last_active'] = ve_start
        rows = [{
            'extension': k[0], **_voice_owner_fields(k[1]),
            'total': v['total'],
            'contestadas': v['contestadas'],
            'no_contestadas': v['total'] - v['contestadas'],
            'tasa': round(v['contestadas'] * 100.0 / v['total'], 2) if v['total'] else 0,
            'duracion_total_seg': v['seg'],
            'today_total': v['today_total'],
            'today_answered': v['today_answered'],
            'last_active': v['last_active'],
            'recorded_count': v['recorded'],
        } for k, v in agg.items()]
        rows.sort(key=lambda r: (-r['total'], r['extension']))
        extra = {}
        if include_accounts:
            rows, extra = _filter_voice_accounts(rows)
        return jsonify({'provider': 'infin8linx', 'date_from': date_from, 'date_to': date_to,
                        'country': cfg.get('country') or '',
                        'countries': voice_cdr_countries(),
                        've_today': _ve_today, **extra,
                        'total': len(rows), 'rows': rows,
                        'report_source': cdr_meta['source'], 'through_ve': cdr_meta.get('until'),
                        'partial': cdr_meta.get('partial', False), 'provider_total': cdr_meta.get('total', 0),
                        'fetched': cdr_meta.get('fetched', len(rows)),
                        'truncated': cdr_meta.get('truncated', False)})


    def _voice_binding_valid(db, user, country, route):
        """Retain legacy uncatalogued phones, reject conflicting catalogue ownership."""
        number = _normalize_extnumber(user.get('extnumber'))
        if not number:
            return False
        if user.get('role') and user['role'] != 'admin':
            return business_policy.voice_bindings(db, user['id']).get(user['id']) == (route.get('extension'), country)
        if route.get('extension'):
            return bool(db.execute(
                'SELECT id FROM extensions WHERE id=? AND assigned_to=? AND country=? AND extnumber=?',
                (route['extension'], user['id'], country, number)).fetchone())
        rows = db.execute("""SELECT country, assigned_to FROM extensions
                         WHERE LOWER(TRIM(extnumber))=LOWER(?)""", (number,)).fetchall()
        return not rows or any(r['country'] in (country, '') and r['assigned_to'] in (None, user['id'])
                               for r in rows)


    @app.route('/api/voice/call', methods=['POST'])
    @login_required
    def voice_place_call_route():
        """Place contact calls through Infinity only."""
        data = request.get_json() or {}
        phones = data.get('phones') or []
        script = (data.get('script') or '').strip()
        contact_names = data.get('contact_names', {}) or {}
        if isinstance(phones, str):
            phones = [phones]
        phones = [str(p).strip() for p in phones if str(p).strip()]
        if not phones:
            return jsonify({'error': 'Telefono(s) requerido(s)'}), 400
        if not script:
            script = '(sin guion)'
        if len(phones) > 200:
            return jsonify({'error': 'Maximo 200 numeros por llamada masiva'}), 400

        # Employee calls require a live extension binding.
        caller_country = ''
        route = {}
        if g.user['role'] != 'admin':
            route = business_policy.member(get_db(), g.user)
            caller_country = route['voice_country']
            if not route['voice']:
                return jsonify(error='Sin extensión autorizada / 未绑定已授权分机'),403
            if data.get('expected_country', caller_country) != caller_country:
                return jsonify(error='Cambió el país de telefonía. Actualice la página antes de llamar.'), 409
        # Never fall back to another country when the binding is missing.
        if g.user.get('role') != 'admin':
            if not caller_country:
                return jsonify(error='Sin extensión autorizada / 未绑定已授权分机'),403
            row = get_db().execute(
                "SELECT 1 FROM voice_configs WHERE country = ? LIMIT 1", (caller_country,)
            ).fetchone()
            if not row:
                return jsonify({
                    'error': 'No hay configuracion de voz para el pais (%s) de este equipo. Contacta al Administrador del Sistema.' % caller_country.upper()
                }), 404
        elif caller_country:
            row = get_db().execute(
                "SELECT 1 FROM voice_configs WHERE country = ? LIMIT 1", (caller_country,)
            ).fetchone()
            if not row:
                caller_country = ''
        cfg = resolve_voice_config(caller_country)
        if not _infinity_ready(cfg):
            return jsonify({'error': 'Infinity no esta configurada o esta desactivada para este pais.'}), 409
        # Extension fija del agente que realiza la llamada.
        caller_ext = (g.user.get('extnumber') or '').strip() if hasattr(g, 'user') else ''
        # Con infin8linx (click-to-call real) cada agente DEBE tener su propia
        # extension fija asignada. Quien no la tiene no puede llamar.
        if not caller_ext:
            return jsonify({'error': 'No tienes una extension/telefono fijo asignado. Contacta a un administrador para asignar tu extension antes de realizar llamadas.'}), 403
        db = get_db()
        if g.user['role'] != 'admin' and not _voice_binding_valid(
                db, g.user, caller_country, route):
            return jsonify(error='Extensión no disponible. Revise Permisos.'), 409
        phones, contact_names = _routed_recipients(phones, contact_names, caller_country)
        contact_cache = build_contact_template_cache(db, phones)
        results = []
        errors = []
        for phone in phones:
            name = contact_names.get(phone, '')
            text = apply_template_vars(script, phone, contact_names, contact_cache)
            res = voice_place_call(phone, config=cfg, forced_ext=caller_ext)
            status = res['status']
            db.execute(
                "INSERT INTO voice_records (phone, contact_name, script, status, call_sid, provider, extnumber, country, customuuid, duration, price, error_msg, initiated_at, finished_at, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), CASE WHEN ? IN ('completed','failed','no-answer','busy','canceled') THEN datetime('now') ELSE NULL END, ?)",
                (phone, name, text, status, res['call_sid'],
                 cfg['provider'],
                 res.get('extnumber', ''),
                 caller_country or ((cfg or {}).get('country') or ''),
                 res.get('customuuid', ''),
                 res['duration'], res['price'], res['error_msg'],
                 status, g.user['id'])
            )
            # Commit each call immediately: a fast Infinity CDR callback may arrive
            # before the whole batch finishes, and a late commit would drop it.
            if status != 'failed':
                work_watch.touch(db, 'dial')
            db.commit()
            results.append({'phone': phone, 'status': status, 'call_sid': res['call_sid'],
                            'extnumber': res.get('extnumber', ''),
                            'customuuid': res.get('customuuid', ''),
                            'error': res['error_msg'], 'simulated': False})
            if status in ('failed', 'no-answer', 'busy'):
                errors.append(phone + ': ' + (res['error_msg'] or VOICE_STATUS_LABELS.get(status, status)))
        db.commit()
        log_send('voice_call', json.dumps({'count': len(results), 'user': g.user['username'],
                         'simulated': False, 'errors': errors[:5]}),
             'success' if not errors else ('partial' if results else 'error'))
        ok = sum(1 for r in results if r['status'] in ('completed', 'initiated', 'ringing', 'answered'))
        msg = f'{ok} llamada(s) iniciada(s)'
        if errors:
            msg += f', {len(errors)} fallida(s)'
        return jsonify({'message': msg, 'results': results, 'errors': errors[:10], 'simulated': False})


    @app.route('/api/voice/records', methods=['GET'])
    @login_required
    def voice_list_records():
        db = get_db()
        page, per_page, offset = pagination_params()
        status = request.args.get('status', '').strip()
        search = request.args.get('search', '').strip()
        date_from, date_to = date_range_params()
        offset = (page - 1) * per_page

        where = ['1=1']
        params = []
        scope_where, scope_params = _scope_where('r', g.user['id'], g.user['role'])
        if scope_where != '1=1':
            where.append(scope_where)
            params.extend(scope_params)
        if status:
            where.append('r.status = ?')
            params.append(status)
        if search:
            where.append('(r.phone LIKE ? OR r.contact_name LIKE ? OR r.script LIKE ?)')
            like = f'%{search}%'
            params.extend([like, like, like])
        if date_from:
            where.append(f"{tz_date_expr('r.created_at', -4)} >= date(?)")
            params.append(date_from)
        if date_to:
            where.append(f"{tz_date_expr('r.created_at', -4)} <= date(?)")
            params.append(date_to)
        where_sql = ' AND '.join(where)

        total = db.execute(f"SELECT COUNT(*) AS c FROM voice_records r WHERE {where_sql}", params).fetchone()['c']
        rows = db.execute(
            f"SELECT r.*, u.username AS sender_username, u.full_name AS sender_full_name "
            f"FROM voice_records r LEFT JOIN users u ON u.id=r.created_by "
            f"WHERE {where_sql} ORDER BY r.id DESC LIMIT ? OFFSET ?",
            params + [per_page, offset]
        ).fetchall()
        items = []
        for r in rows:
            items.append({
                'id': r['id'], 'phone': r['phone'], 'contact_name': r['contact_name'] or '',
                'script': r['script'], 'status': r['status'],
                'status_label': VOICE_STATUS_LABELS.get(r['status'], r['status']),
                'call_sid': r['call_sid'] or '', 'provider': r['provider'] or '',
                'ext_used': r['extnumber'] or '',
                'duration': r['duration'] or 0, 'price': float(r['price'] or 0),
                'error_msg': r['error_msg'] or '',
                'record_file': (r['record_file'] or '') if 'record_file' in r.keys() else '',
                'provider_uuid': (r['provider_uuid'] or '') if 'provider_uuid' in r.keys() else '',
                'hangupcause': (r['hangupcause'] or 0) if 'hangupcause' in r.keys() else 0,
                # All DB voice timestamps are naive UTC; expose them in Venezuela
                # time (America/Caracas, UTC-4) so browser tz never changes output.
                'answer_at': _utc_to_ve(r['answer_at']) if 'answer_at' in r.keys() else None,
                'initiated_at': _utc_to_ve(r['initiated_at']),
                'finished_at': _utc_to_ve(r['finished_at']),
                'created_at': _utc_to_ve(r['created_at']),
                'created_by': r['created_by'],
                'sender_username': r['sender_username'] or '',
                'sender_full_name': r['sender_full_name'] or '',
            })
        return jsonify({'records': items, 'total': total, 'page': page, 'per_page': per_page})


    @app.route('/api/voice/hangup', methods=['POST'])
    @login_required
    def voice_hangup_route():
        """Hang up an active Infinity call on the record's extension.

        Infinity exposes App.Sip_Call.HangupCall (per the voice API docs);
        the dial button uses MakeCall and this route completes the lifecycle
        by releasing the agent's extension/line.
        """
        data = request.get_json() or {}
        record_id = data.get('id')
        call_sid = (data.get('call_sid') or '').strip()
        if not record_id and not call_sid:
            return jsonify({'error': 'id o call_sid requerido'}), 400

        db = get_db()
        user = g.user
        role = user['role']
        uid = user['id']
        params = []
        where = ''
        if record_id:
            where = 'id=?'
            params.append(record_id)
        else:
            where = 'call_sid=?'
            params.append(call_sid)
        scope_where, scope_params = _scope_where_unnamed(uid, role)
        if scope_where != '1=1':
            where += ' AND ' + scope_where
            params.extend(scope_params)
        row = db.execute(
            "SELECT id, call_sid, extnumber, phone, status, country FROM voice_records WHERE " + where,
            tuple(params)
        ).fetchone()
        if not row:
            return jsonify({'error': 'Llamada no encontrada'}), 404

        ext = (row['extnumber'] or '').strip()
        if not ext:
            return jsonify({'error': 'La llamada no tiene extension registrada; no se puede colgar'}), 400

        rec_country = (row['country'] if 'country' in row.keys() else '') or ''
        user_country = (user['country'] if 'country' in user.keys() else '') or ''
        config = resolve_voice_config(rec_country or user_country or '')
        if (config or {}).get('provider') != 'infin8linx':
            return jsonify({'error': 'El proveedor actual no soporta colgado en tiempo real'}), 400

        ok, err = infin8linx_hangup(config, ext)
        if not ok:
            return jsonify({'error': err or 'No se pudo colgar la llamada'}), 502

        db.execute(
            "UPDATE voice_records SET status='canceled', finished_at=datetime('now') WHERE id=?",
            (row['id'],)
        )
        db.commit()
        try:
            log_send('voice_hangup', 'Colgo llamada %s ext %s' % (row['call_sid'] or row['id'], ext), 'success')
        except Exception:
            pass
        return jsonify({'success': True, 'status': 'canceled', 'message': 'Llamada colgada'})


    @app.route('/api/voice/monitor', methods=['GET'])
    @login_required
    def voice_monitor():
        """Panel de monitoreo de llamadas (salud del canal de voz).

        Aggregates: per-status counts for today (Venezuela calendar day UTC-4,
        same convention as the voice records pages), calls stuck in intermediate
        states (initiated/pending/ringing/answered older than 15 min == CDR likely
        never coming back), callback liveness (last CDR/status callback received +
        count in the last 24h) and per-country health badges. Same role scope as
        the voice records endpoints (`_scope_where`).
        """
        datetime = deps.clock()
        db = get_db()
        uid = g.user['id']
        role = g.user['role']
        scope_where, scope_params = _scope_where('r', uid, role)
        now = datetime.utcnow()
        fmt = '%Y-%m-%d %H:%M:%S'
        # "Hoy" = dia calendario de Venezuela (UTC-4), igual que las paginas de voz.
        start_utc = ((now - timedelta(hours=4)).replace(hour=0, minute=0, second=0, microsecond=0)
                     + timedelta(hours=4))
        end_utc = start_utc + timedelta(days=1)
        start_s = start_utc.strftime(fmt)
        end_s = end_utc.strftime(fmt)

        # 1) Today per-status counts.
        if scope_where == '1=1':
            where_day = ' WHERE r.created_at >= ? AND r.created_at < ?'
        else:
            where_day = ' WHERE ' + scope_where + ' AND r.created_at >= ? AND r.created_at < ?'
        rows = db.execute(
            "SELECT r.status AS st, COUNT(*) AS c, "
            "COALESCE(SUM(CASE WHEN r.status='completed' THEN r.duration ELSE 0 END),0) AS secs "
            "FROM voice_records r" + where_day + " GROUP BY r.status",
            scope_params + [start_s, end_s]).fetchall()
        today = {'total': 0, 'completed': 0, 'no_answer': 0, 'busy': 0, 'failed': 0,
                 'canceled': 0, 'initiated': 0, 'ringing': 0, 'answered': 0, 'pending': 0,
                 'talk_secs': 0}
        for r in rows:
            st = r['st'] if not isinstance(r, tuple) else str(r[0] or '')
            c = int(r['c'] if not isinstance(r, tuple) else r[1] or 0)
            secs = int(r['secs'] if not isinstance(r, tuple) else r[2] or 0)
            today['total'] += c
            if st in today:
                today[st] = c
                if st == 'completed':
                    today['talk_secs'] = secs
        today['success_rate'] = round(today['completed'] * 100.0 / today['total'], 1) if today['total'] else 0.0

        # 2) Stale calls: intermediate states that never became terminal in 15 min.
        stale_cutoff = (now - timedelta(minutes=15)).strftime(fmt)
        conds = []
        if scope_where != '1=1':
            conds.append(scope_where)
        conds.append("r.status IN ('initiated','pending','ringing','answered')")
        conds.append("(r.initiated_at IS NULL OR r.initiated_at < ?)")
        stale_rows = db.execute(
            "SELECT r.id, r.phone, r.status, r.extnumber, r.country, r.initiated_at "
            "FROM voice_records r WHERE " + " AND ".join(conds) + " ORDER BY r.id DESC LIMIT 25",
            scope_params + [stale_cutoff]).fetchall()
        stale = []
        for r in stale_rows:
            d = dict(r) if not isinstance(r, tuple) else {
                'id': r[0], 'phone': r[1], 'status': r[2], 'extnumber': r[3],
                'country': r[4], 'initiated_at': r[5]}
            mins = -1
            try:
                ia = (d.get('initiated_at') or '')
                if ia:
                    mins = max(0, int((now - datetime.strptime(str(ia)[:19], fmt)).total_seconds() // 60))
            except Exception:
                mins = -1
            # Display timestamps in Venezuela time (storage is naive UTC) so the
            # frontend renders the same string directly, like the other voice pages.
            d['initiated_at'] = _utc_to_ve(d.get('initiated_at'))
            d['minutes'] = mins
            d['status_label'] = VOICE_STATUS_LABELS.get(d.get('status'), d.get('status'))
            stale.append(d)

        # 3) Callback liveness (rows written by the CDR / status handlers).
        last = None
        cb_24h = 0
        try:
            last = db.execute(
                "SELECT action, created_at, details FROM send_logs "
                "WHERE action IN ('voice_cdr','voice_cdr_status') ORDER BY id DESC LIMIT 1"
            ).fetchone()
            cb_24h = db.execute(
                "SELECT COUNT(*) AS c FROM send_logs "
                "WHERE action IN ('voice_cdr','voice_cdr_status') AND created_at >= ?",
                ((now - timedelta(hours=24)).strftime(fmt),)).fetchone()['c']
            if isinstance(last, tuple):
                last = {'action': last[0], 'created_at': last[1], 'details': last[2]}
        except Exception:
            last = None
            cb_24h = 0
        callback = {
            'last_action': (last['action'] if last else '') or '',
            'last_at': _utc_to_ve((last['created_at'] if last else '') or ''),
            'count_24h': int(cb_24h or 0),
        }

        # 4) Per-country today totals vs configured badge.
        cc_conds = []
        if scope_where != '1=1':
            cc_conds.append(scope_where)
        cc_conds.append("r.created_at >= ? AND r.created_at < ?")
        cc_rows = db.execute(
            "SELECT COALESCE(r.country,'') AS cc, COUNT(*) AS total, "
            "SUM(CASE WHEN r.status='completed' THEN 1 ELSE 0 END) AS done, "
            "SUM(CASE WHEN r.status IN ('initiated','pending') THEN 1 ELSE 0 END) AS stuck "
            "FROM voice_records r WHERE " + " AND ".join(cc_conds) + " GROUP BY COALESCE(r.country,'')",
            scope_params + [start_s, end_s]).fetchall()
        cc_agg = {}
        for r in cc_rows:
            d = dict(r) if not isinstance(r, tuple) else {'cc': r[0] or '', 'total': r[1], 'done': r[2], 'stuck': r[3]}
            cc = d['cc'] or ''
            cc_agg[cc] = {'country': cc, 'total': int(d['total'] or 0),
                          'completed': int(d['done'] or 0), 'stuck': int(d['stuck'] or 0)}
        vcs = db.execute("SELECT country, provider, api_domain, voice_appid, voice_accesskey, is_active "
                         "FROM voice_configs ORDER BY id").fetchall()
        countries = []
        for vc in vcs:
            d = _voice_cfg_to_dict(vc)
            cc = (d.get('country') or '').strip()
            b = cc_agg.get(cc, {'country': cc, 'total': 0, 'completed': 0, 'stuck': 0})
            countries.append({
                'country': cc,
                'configured': _infinity_ready(d),
                'total': b['total'],
                'completed': b['completed'],
                'stuck': b['stuck'],
            })

        return jsonify({
            'today': today,
            'stale': stale,
            'stale_cutoff_minutes': 15,
            'callback': callback,
            'countries': countries,
            'scope': 'admin' if role == 'admin' else 'team',
        })


    @app.route('/api/voice/recording', methods=['GET'])
    @login_required
    def voice_recording_url():
        """Return a (short-lived) recording download URL for a call.

        Uses Infinity App.Sip_Cdr.GetRecodeFile. Requires record_file from CDR.
        """
        rid = request.args.get('id', type=int)
        if not rid:
            return jsonify({'error': 'id requerido'}), 400
        db = get_db()
        scope_where = '1=1'
        scope_params = []
        if g.user['role'] == 'team_member':
            scope_where = 'created_by = ?'
            scope_params = [g.user['id']]
        elif g.user['role'] == 'team_admin':
            scope_where = 'created_by IN (SELECT id FROM users WHERE id=? OR team_creator_id=?)'
            scope_params = [g.user['id'], g.user['id']]
        row = db.execute(
            f"SELECT id, record_file, country, created_by FROM voice_records WHERE id=? AND {scope_where}",
            [rid] + scope_params
        ).fetchone()
        if not row:
            return jsonify({'error': 'Llamada no encontrada'}), 404
        record_file = (row['record_file'] if 'record_file' in row.keys() else '') or ''
        if not record_file:
            return jsonify({'error': 'Esta llamada no tiene grabacion disponible'}), 404
        rec_country = (row['country'] if 'country' in row.keys() else '') or ''
        user_country = (g.user['country'] if 'country' in g.user.keys() else '') or ''
        config = resolve_voice_config(rec_country or user_country or '')
        if (config or {}).get('provider') != 'infin8linx':
            return jsonify({'error': 'El proveedor no soporta grabaciones'}), 400
        url, err = infin8linx_get_record_url(config, record_file)
        if err:
            return jsonify({'error': err}), 502
        return jsonify({'url': url, 'record_file': record_file})


    @app.route('/api/voice/cdr-recording', methods=['GET'])
    @login_required
    def voice_cdr_recording_url():
        """Resolve a recording URL straight from the raw CDR table (no DB id).

        The public CDR page (`/api/voice/cdr`) lists Infinity raw records that
        carry only `recordfilename`, not a `voice_records.id`, so the existing
        `/api/voice/recording?id=` endpoint cannot serve them. This endpoint takes
        `country` (mx/co/pe, must resolve to a REAL Infinity config) + `record`
        (the recordfilename) and returns the short-lived download URL.
        Login required: the CDR table itself is public read-only, but recordings
        are sensitive so their URLs stay behind auth.
        """
        record = (request.args.get('record') or '').strip()
        if not record:
            return jsonify({'error': 'record (recordfilename) requerido'}), 400
        cfg, err_resp, err_code = deps._voice_cdr_require_infinity(request.args.get('country'))
        if err_resp is not None:
            return err_resp, err_code
        url, err = infin8linx_get_record_url(cfg, record)
        if err:
            return jsonify({'error': err}), 502
        return jsonify({'url': url, 'record_file': record, 'country': cfg.get('country') or ''})


    @app.route('/api/voice/query-status', methods=['POST'])
    @login_required
    def voice_query_status_route():
        data = request.get_json() or {}
        call_sid = (data.get('call_sid') or '').strip()
        record_id = data.get('id')
        if not call_sid and record_id:
            db = get_db()
            row = db.execute("SELECT call_sid FROM voice_records WHERE id=?", (record_id,)).fetchone()
            if row:
                call_sid = row['call_sid'] or ''
        if not call_sid:
            return jsonify({'error': 'call_sid requerido'}), 400
        if not call_sid.startswith('INF'):
            return jsonify({
                'success': True,
                'status': 'initiated',
                'live_status_supported': False,
                'message': 'No se pudo consultar el estado en tiempo real; proveedor no soportado o llamada simulada.'
            }), 200

        # INF identifies the provider. Resolve credentials by the record's country
        # inside voice_query_status, never by the first active account.
        info = voice_query_status(call_sid, {'provider': 'infin8linx'})
        if not info:
            return jsonify({
                'success': True,
                'status': 'initiated',
                'live_status_supported': False,
                'message': 'No se pudo consultar el estado en tiempo real con Infinity.'
            }), 200
        result = _voice_save_bill(info['row'], info['bill'], info['country'], callback=False)
        return jsonify(success=True, price=info['price'], **result)


    @app.route('/api/config/voice', methods=['GET'])
    @admin_required
    def voice_get_config():
        # List all per-country voice configs (like sms_api_configs).
        return jsonify({'configs': list_voice_configs()})


    @app.route('/api/config/voice', methods=['POST'])
    @admin_required
    def voice_create_config():
        data = request.get_json() or {}
        name = (data.get('name') or '').strip()
        country = normalize_country(data.get('country'))
        if not name:
            return jsonify({'error': 'Nombre es requerido'}), 400
        if not country:
            return jsonify({'error': 'Pais invalido (use mx/co/pe)'}), 400
        db = get_db()
        exists = db.execute("SELECT id FROM voice_configs WHERE country = ?", (country,)).fetchone()
        if exists:
            return jsonify({'error': 'Ya existe una configuracion para este pais'}), 409
        cursor = db.execute(
            "INSERT INTO voice_configs (name, country, provider, is_active) VALUES (?, ?, 'infin8linx', ?)",
            (name, country, True)
        )
        db.commit()
        return jsonify({'message': 'Configuracion creada', 'id': cursor.lastrowid}), 201


    @app.route('/api/config/voice/<int:config_id>', methods=['PUT'])
    @admin_required
    def voice_update_config(config_id):
        data = request.get_json() or {}
        db = get_db()
        row = db.execute("SELECT * FROM voice_configs WHERE id = ?", (config_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Configuracion no encontrada'}), 404
        row = provider_secrets.read_row('voice_configs', row)
        name = (data.get('name') or row.get('name') or '').strip()
        country = normalize_country(data.get('country', row.get('country')))
        provider = (data.get('provider') or row.get('provider') or 'infin8linx').strip().lower()
        if provider not in ('simulation', 'infin8linx'):
            return jsonify({'error': 'Proveedor invalido'}), 400
        api_domain = (data.get('api_domain') if 'api_domain' in data else row.get('api_domain')) or ''
        # Normalize: store host[:port] without scheme so the UI stays clean;
        # _voice_api_url() prepends https:// on every request.
        api_domain = api_domain.strip()
        if api_domain.startswith(('http://', 'https://')):
            api_domain = re.sub(r'^https?://', '', api_domain)
        api_domain = api_domain.rstrip('/')
        voice_appid = (data.get('voice_appid') if 'voice_appid' in data else row.get('voice_appid')) or ''
        from_number = (data.get('from_number') if 'from_number' in data else row.get('from_number')) or ''
        dest_prefix_raw = data.get('dest_prefix') if 'dest_prefix' in data else row.get('dest_prefix')
        dest_prefix = ''.join(ch for ch in str(dest_prefix_raw or '') if ch.isdigit())
        new_ak = data.get('voice_accesskey')
        previous = row.get('voice_accesskey') or ''
        voice_accesskey = provider_secrets.for_update('voice_configs.voice_accesskey', previous, new_ak)
        is_active = 1 if data.get('is_active', row['is_active']) else 0
        # Keep the legacy database marker for incomplete credentials. Calls are disabled.
        provider = 'infin8linx' if (api_domain.strip() and voice_appid.strip() and voice_accesskey.strip()) else 'simulation'

        token_reset = (
            ('voice_appid' in data and (voice_appid or '') != (row.get('voice_appid') or ''))
            or bool(new_ak and new_ak.strip() and new_ak.strip() != previous)
        )
        sets = ("name=?, country=?, provider=?, api_domain=?, voice_appid=?, voice_accesskey=?,"
                " from_number=?, dest_prefix=?, is_active=?, updated_at=datetime('now')")
        params = [name, country, provider, api_domain.strip(), voice_appid.strip(),
                  voice_accesskey, from_number.strip(), dest_prefix, is_active]
        if token_reset:
            sets += ", voice_token='', voice_token_expiry=0"
            _INFIN_TOKEN_CACHE.pop('vcfg:%s' % config_id, None)
        params.append(config_id)
        db.execute("UPDATE voice_configs SET " + sets + " WHERE id=?", params)
        db.commit()
        return jsonify({
            'message': 'Configuracion actualizada',
            'provider': provider,
            'configured': bool(is_active and provider == 'infin8linx'),
        })


    @app.route('/api/config/voice/<int:config_id>', methods=['DELETE'])
    @admin_required
    def voice_delete_config(config_id):
        db = get_db()
        db.execute("DELETE FROM voice_configs WHERE id=?", (config_id,))
        db.commit()
        _INFIN_TOKEN_CACHE.pop('vcfg:%s' % config_id, None)
        return jsonify({'message': 'Configuracion eliminada'})


    @app.route('/api/config/voice/test', methods=['POST'])
    @admin_required
    def voice_test_config():
        """Validate Infinity credentials for a given config id or country."""
        datetime = deps.clock()
        data = json_body()
        pull_requested = bool(data.get('pull'))
        config_id = data.get('config_id')
        db = get_db()
        if config_id:
            row = db.execute("SELECT * FROM voice_configs WHERE id = ?", (config_id,)).fetchone()
            if not row:
                return jsonify({'error': 'Configuracion no encontrada'}), 404
            cfg = provider_secrets.read_row('voice_configs', row)
            cfg['provider'] = (cfg.get('provider') or '').lower()
        else:
            country = normalize_country(data.get('country') or request.args.get('country'))
            cfg = resolve_voice_config(country)
        if not cfg or not is_voice_configured(cfg.get('country')):
            return jsonify({'error': 'API de voz no configurada para este pais'}), 400
        if cfg['provider'] == 'infin8linx':
            raw_domain = (cfg.get('api_domain') or '').strip()
            appid = (cfg.get('voice_appid') or '').strip()
            accesskey = (cfg.get('voice_accesskey') or '').strip()
            if not (raw_domain and appid and accesskey):
                return jsonify({'error': 'Faltan URL, AppID o AccessKey para probar'}), 400
            # Probe connectivity over https then http (whichever answers first).
            scheme, resp, conn_err = _voice_probe_host(cfg, appid, accesskey, timeout=10)
            if not scheme:
                return jsonify({
                    'error': (conn_err or 'No se pudo conectar') +
                             '. Verifique que el servidor tenga salida al host/puerto '
                             '(firewall/security group) y que la URL sea correcta.'
                }), 400
            # Parse the answer from the reachable endpoint.
            try:
                data = resp.json() if resp is not None else {}
            except Exception:
                return jsonify({'error': 'Respuesta no JSON en %s://%s (revisar URL/puerto)'
                                         % (scheme, re.sub(r'^https?://', '', raw_domain))}), 400
            if int(data.get('ret', 0)) != 200:
                return jsonify({'error': str(data.get('msg') or ('HTTP %s - revisar credenciales/URL' % (resp.status_code if resp else '?')))[:300]}), 400
            body = data.get('data') or {}
            if int(body.get('status', 1)) != 0:
                errs = body.get('errors') or {}
                return jsonify({'error': str(body.get('desc') or errs.get('codemsg') or 'Credenciales rechazadas')[:300]}), 400
            token = ((body.get('result') or {}).get('token') or '').strip()
            if not token:
                return jsonify({'error': 'El servidor no devolvio token'}), 400
            # Use the same encrypted persistence path as normal token refresh.
            _persist_voice_scheme_and_token(cfg, scheme, token, int(time.time()) + 12 * 3600)
            if pull_requested:
                # Data-call probe: after a successful login, pull a small sample of
                # records via App.Sip_Cdr.GetBill to prove the CDR endpoint works.
                try:
                    fresh = db.execute(
                        "SELECT * FROM voice_configs WHERE id=?", (cfg['id'],)).fetchone()
                    fresh_cfg = provider_secrets.read_row('voice_configs', fresh) if fresh else cfg
                    # Infinity interpreta starttime/endtime en SU zona horaria local
                    # (_voice_server_tz_hours, default +8) — igual que en cdr/consulta
                    # activa. Enviar UTC crudo desplazaria la ventana 8h y el probe
                    # podria no ver llamadas recientes; aqui expresamos "ahora" en la
                    # hora del operador.
                    _op_now = datetime.utcnow() + timedelta(hours=_voice_server_tz_hours())
                    w_start = (_op_now - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')
                    w_end = (_op_now + timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S')
                    bills, total, berr = infin8linx_get_records(
                        fresh_cfg, w_start, w_end, page=1, perpage=3,
                        syncflag=3, direction=3, callmethod=3)
                    if berr:
                        app.logger.warning('[voice-test] login OK but GetBill failed: %s', berr[:200])
                        return jsonify({
                            'success': False,
                            'error': 'Login OK, pero al leer registros: %s' % berr
                        }), 400
                    sample = []
                    for b in (bills or [])[:3]:
                        sample.append({
                            'uuid': b.get('uuid'),
                            'extnumber': b.get('extnumber'),
                            'destnumber': b.get('destnumber'),
                            'starttime': b.get('starttime'),
                            'endtime': b.get('endtime'),
                            'billsec': b.get('billsec'),
                            'hangupcause': b.get('hangupcause'),
                            'customuuid': b.get('customuuid'),
                        })
                    return jsonify({
                        'success': True, 'pull': True, 'totalitems': total,
                        'sample': sample,
                        'message': 'Conexion OK con Infinity; %d registros disponibles '
                                   '(mostrando %d).' % (total, len(sample))
                    })
                except Exception as e:  # noqa: BLE001
                    return jsonify({'success': False,
                                    'error': 'Error al leer registros', 'error_id': _log_error(e)}), 400
            label = COUNTRY_LABELS.get(cfg.get('country'), 'General')
            return jsonify({'success': True,
                            'message': 'Conexion OK con Infinity (%s) via %s' % (label, scheme.upper()),
                            'scheme': scheme,
                            'token_preview': (token[:6] + '...' + token[-4:]) if len(token) > 12 else 'OK'})
        return jsonify({'error': 'Proveedor no soportado'}), 400

    return SimpleNamespace(
        _voice_cdr_require_infinity=_voice_cdr_require_infinity,
        _cdr_report_dates=_cdr_report_dates,
        admin_voice_report=admin_voice_report,
        agent_voice=agent_voice,
        _voice_report_bills=_voice_report_bills,
        _voice_owner_fields=_voice_owner_fields,
        _voice_account_label=_voice_account_label,
        _filter_voice_accounts=_filter_voice_accounts,
        _append_voice_accounts_csv=_append_voice_accounts_csv,
        voice_cdr_export=voice_cdr_export,
        voice_extension_stats=voice_extension_stats,
        admin_voice_extension_summary=admin_voice_extension_summary,
        voice_extension_summary=voice_extension_summary,
        _voice_binding_valid=_voice_binding_valid,
        voice_place_call_route=voice_place_call_route,
        voice_list_records=voice_list_records,
        voice_hangup_route=voice_hangup_route,
        voice_monitor=voice_monitor,
        voice_recording_url=voice_recording_url,
        voice_cdr_recording_url=voice_cdr_recording_url,
        voice_query_status_route=voice_query_status_route,
        voice_get_config=voice_get_config,
        voice_create_config=voice_create_config,
        voice_update_config=voice_update_config,
        voice_delete_config=voice_delete_config,
        voice_test_config=voice_test_config,
    )
