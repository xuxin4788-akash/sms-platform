import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { escapeHtml, todayLocalStr, withToday, voiceCdrClock } from '../core/format.js';
import { changeVoiceAccount, resetVoiceAccounts, voiceAccountCells, voiceAccountFilters, voiceAccountView, voiceReportUrl, voiceSourceNotice } from './voice-filters.js';

export function createPage({ loadingHtml, showToast, panelConfirm, refreshConfigPage, VOICE_COUNTRY_LABELS, navigateTo, watchReport }) {
    // Normalize a datetime-local value ('2026-12-14T00:00' — seconds omitted on
    // whole hours) into 'YYYY-MM-DD HH:MM:SS' before sending to the CDR APIs.
    function normalizeCdrTime(value) {
        if (!value) return '';
        var s = String(value).replace('T', ' ');
        s = s.trim();
        if (s.length === 16) s += ':00';          // yyyy-mm-dd hh:mm  → :00
        else if (s.length === 10) s += ' 00:00:00'; // bare date → start of day
        return s;
    }

    // Voice monitor and shared date formatting.
    var VOICE_STATUS_BADGE = {
        'pending': 'badge-gray',
        'initiated': 'badge-blue',
        'ringing': 'badge-blue',
        'answered': 'badge-blue',
        'completed': 'badge-green',
        'failed': 'badge-red',
        'no-answer': 'badge-yellow',
        'busy': 'badge-yellow',
        'canceled': 'badge-gray'
    };
    var VOICE_STATUS_LABELS = {
        'pending': 'Pendiente', 'initiated': 'Iniciada', 'ringing': 'Llamando',
        'answered': 'Contestada', 'completed': 'Completada', 'failed': 'Fallida',
        'no-answer': 'Sin respuesta', 'busy': 'Ocupado', 'canceled': 'Cancelada'
    };

    function getVoiceStatusBadge(status) {
        var cls = VOICE_STATUS_BADGE[status] || 'badge-gray';
        var label = VOICE_STATUS_LABELS[status] || status;
        return '<span class="badge ' + cls + '">' + escapeHtml(label) + '</span>';
    }

    // ============================================================
    // CDR 话单明细 (f1) + 分机话务统计 (f2) - Admin only
    // ============================================================
    var VOICE_CDR_DIR_LABEL = { '1': '呼入', '2': '呼出' };
    var VOICE_CDR_HANGUP_LABEL = { '10040': '主叫挂机', '10041': '被叫挂机' };
    var VOICE_CDR_METHOD_LABEL = {
        '0': '任意', '1': '内部分机', '2': '手拨', '3': 'API呼叫',
        '4': '双呼', '5': '预测外呼', '6': 'IVR/群呼'
    };

    function setCdrToday() {
        const day = todayLocalStr();
        state.voiceCdr.dateFrom = day + ' 00:00:00';
        state.voiceCdr.dateTo = day + ' 23:59:59';
    }

    var VOICE_ACCOUNT_HEADERS = ['所属团队', '员工账户'];

    function resetVoiceReport(key) {
        var st = state[key];
        st.country = st.resolvedCountry = '';
        resetVoiceAccounts(st);
        if (key === 'voiceCdr') {
            setCdrToday();
            st.page = 1;
            renderVoiceCdr(document.getElementById('page-content'));
        } else {
            st.dateFrom = st.dateTo = todayLocalStr();
            renderVoiceCdrStats(document.getElementById('page-content'));
        }
    }

    function voiceCdrExtUrl() {
        var st = state.voiceCdr;
        var params = new URLSearchParams();
        if (st.country) params.set('country', st.country);
        if (st.dateFrom) params.set('date_from', st.dateFrom);
        if (st.dateTo) params.set('date_to', st.dateTo);
        if (st.ext) params.set('ext', st.ext.trim());
        if (st.dest) params.set('dest', st.dest.trim());
        if (st.answered) params.set('answered', st.answered);
        if (st.direccion) params.set('direccion', st.direccion);
        if (st.metodo) params.set('metodo', st.metodo);
        if (st.page) params.set('page', st.page);
        if (st.perPage) params.set('per_page', st.perPage);
        if (st.forceRefresh) params.set('refresh', '1');
        return params.toString();
    }

    // Shared CSV download for CDR exports: carries the server's truncation signal
    // (X-Export-Truncated header + Content-Disposition with the _INCOMPLETO_ marker)
    // into the final file name and surfaces a blocking-quality notice, so an
    // incomplete reconciliation report can never be mistaken for the full one
    // (review P1-01 — the front used to overwrite the server file name and lost
    // the truncation marker entirely).
    async function downloadCsvExport(url, fallbackName) {
        var response = await fetch(url, { credentials: 'include' });
        if (!response.ok) {
            var dataE = await response.json().catch(function () { return {}; });
            throw new Error(dataE.error || 'Error al exportar');
        }
        var until = response.headers.get('X-Archive-Until');
        if (until) showToast('仅导出已同步部分，截止 ' + until + '（VE，不含该秒）', 'warning');
        var truncated = response.headers.get('X-Export-Truncated') === '1';
        var fileName = fallbackName;
        var cd = response.headers.get('Content-Disposition') || '';
        var m = /filename="?([^";]+)"?/.exec(cd);
        if (m && m[1]) fileName = m[1];
        var blob = await response.blob();
        var url2 = window.URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url2;
        a.download = fileName;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        window.URL.revokeObjectURL(url2);
        if (truncated) {
            var total = response.headers.get('X-Provider-Total') || '-';
            var got = response.headers.get('X-Exported-Rows') || '-';
            showToast('Datos INCOMPLETOS (' + got + '/' + total + '). Reduzca el rango de fechas.', 'error');
        } else {
            showToast('Exportacion completada', 'success');
        }
    }

    async function voiceCdrExport() {
        var btn = document.getElementById('voice-cdr-export-btn');
        var defaultHtml = btn ? btn.innerHTML : '';
        if (btn) { btn.disabled = true; btn.innerHTML = 'Exportando...'; }
        try {
            const st = state.voiceCdr.applied;
            if (!st) return;
            const qs = new URLSearchParams(st.query);
            for (const key of ['page','per_page','refresh']) qs.delete(key);
            qs.set('export', '1');
            await downloadCsvExport(voiceReportUrl('cdr', st, qs),
                'cdr_voice_' + (st.dateFrom || 'all') + '_' + (st.dateTo || 'all') + (st.ext ? '_' + st.ext : '') + '.csv');
        } catch (err) {
            showToast(err.message, 'error');
        } finally {
            if (btn) { btn.disabled = false; btn.innerHTML = defaultHtml; }
        }
    }

    function voiceCdrRecordingUrl(record, country, download = false) {
        const qs = new URLSearchParams();
        if (country) qs.set('country', country);
        qs.set('record', record);
        qs.set('stream', '1');
        if (download) qs.set('download', '1');
        const scoped = ['data_agent','trainer'].includes(state.user?.role);
        return (scoped ? '/api/agent/voice/' : '/api/voice/') + 'cdr-recording?' + qs;
    }

    async function voiceCdrDownloadRecord(record, country, button) {
        if (button?.disabled) return;
        const label = button?.textContent;
        if (button) {
            button.disabled = true;
            button.textContent = smsText('Descargando…', '正在下载…');
        }
        try {
            const response = await fetch(voiceCdrRecordingUrl(record, country, true), {
                credentials: 'same-origin', redirect: 'error'
            });
            if (!response.ok || !response.headers.get('Content-Type')?.startsWith('audio/')) throw Error();
            const blob = await response.blob();
            if (!blob.size) throw Error();
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = response.headers.get('Content-Disposition')?.match(/"(recording\.[a-z0-9]+)"/)?.[1] || 'recording.mp3';
            document.body.append(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(link.href), 30000);
        } catch {
            showToast(smsText('No se pudo descargar la grabación', '录音下载失败'), 'error');
        } finally {
            if (button) { button.disabled = false; button.textContent = label; }
        }
    }

    function voiceCdrPlayRecord(record, country) {
        if (document.getElementById('cdr-player')) return;
        const dialog = document.createElement('dialog');
        dialog.id = 'cdr-player';
        dialog.className = 'watch-dialog';
        dialog.setAttribute('aria-labelledby', 'cdr-player-title');
        dialog.innerHTML = `<header><strong id="cdr-player-title">Grabación de llamada</strong>
            <button class="btn btn-secondary" type="button">Cerrar</button></header>
            <p role="status">Cargando grabación…</p>
            <audio controls autoplay preload="metadata" style="width:100%"></audio>
            <footer><button class="btn btn-primary" type="button">Descargar</button></footer>`;
        const audio = dialog.querySelector('audio');
        const status = dialog.querySelector('p');
        const download = dialog.querySelector('footer button');
        download.onclick = () => voiceCdrDownloadRecord(record, country, download);
        dialog.querySelector('header button').onclick = () => dialog.close();
        audio.onloadedmetadata = () => { status.hidden = true; };
        audio.onerror = () => {
            status.hidden = false;
            status.textContent = smsText('No se pudo cargar la grabación', '录音加载失败');
        };
        dialog.onclose = () => {
            audio.onerror = audio.onloadedmetadata = null;
            audio.pause();
            audio.removeAttribute('src');
            audio.load();
            dialog.remove();
        };
        document.body.append(dialog);
        dialog.showModal();
        audio.src = voiceCdrRecordingUrl(record, country);
    }

    // 复现 Infinity 呼叫记录表（截图③）：被叫 / 主叫 / 分机 / 方向 / 类型 / 时间 / 应答 / 结束 / 等待 / 通话时长 / 操作
    var VOICE_CDR_HEADERS = [
        '被叫号码', '主叫号码', '分机号码', '呼叫方向', '呼叫类型',
        '呼叫时间', '应答时间', '结束时间', '等待时长', '通话时长', '操作'
    ];

    function trackVoiceInputs(container) {
        // Compare mounted values, since browsers normalize datetime-local seconds.
        const fields = Array.from(container.querySelectorAll('.page-filter input'), field => [field,field.value]);
        return () => fields.some(([field,value]) => field.value !== value);
    }

    async function renderVoiceCdr(container, mode='start', background=false) {
        if (!background) container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando CDR...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            if (!state.voiceCdr) state.voiceCdr = withToday({ page: 1, perPage: 10, total: 0, ext: '', dest: '', answered: '', direccion: '', metodo: '', country: '' }, true);
            const query = voiceCdrExtUrl();
            const st = state.voiceCdr;
            const applied = {query, dateFrom:st.dateFrom, dateTo:st.dateTo, ext:st.ext,
                             teamId:st.teamId, accountId:st.accountId};
            var data = await api(voiceReportUrl('cdr', applied, query), {headers:{'X-Report-Refresh':mode}});
            if (!pendingView?.isConnected) return;
            if (data.country) {
                const resolved = new URLSearchParams(applied.query);
                resolved.set('country', data.country);
                applied.query = resolved.toString();
            }
            st.applied = applied;
            state.voiceCdr.forceRefresh = 0;
            state.voiceCdr.total = data.total || 0;
            state.voiceCdr.resolvedCountry = data.country || '';
            var records = data.records || [];
            var totalPages = Math.max(1, Math.ceil((data.total || 0) / (data.per_page || 10)));

            // 国家下拉（真实 Infinity 配置列表；默认 = 后端实际生效的国家）
            var countries = data.countries || [];
            var curCountry = state.voiceCdr.country || data.country || '';
            function countrySelectCdr() {
                var opts = '<option value="">(自动)</option>' + countries.map(function (c) {
                    var sel = c.country === curCountry ? ' selected' : '';
                    return '<option value="' + escapeHtml(c.country) + '"' + sel + '>' + escapeHtml(c.label) + '</option>';
                }).join('');
                return '<select class="form-control" style="max-width:150px;" onchange="resetVoiceAccounts(state.voiceCdr);state.voiceCdr.country=this.value;state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">' + opts + '</select>';
            }

            // 本页聚合统计
            var outbound = 0, inbound = 0, answered = 0, pageDur = 0;
            records.forEach(function (r) {
                if (String(r.direccion) === '2') outbound++;
                else if (String(r.direccion) === '1') inbound++;
                if (r.respuesta) answered++;
                pageDur += Number(r.duracion_seg) || 0;
            });

            var filterHtml =
                '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">呼叫记录</h1>' +
                '<span class="badge header-badge" style="background:var(--ink);color:#fff;margin-left:8px;white-space:nowrap;">Zona horaria: Venezuela (UTC-4)</span>' +
                (data.country ? '<span class="badge header-badge" style="background:var(--primary);color:#fff;margin-left:8px;">' + escapeHtml(data.country) + '</span>' : '') +
                '<div class="filter-row filter-row-multi">' +
                countrySelectCdr() + voiceAccountFilters(data, 'voiceCdr') +
                '<input type="datetime-local" lang="es" step="1" class="form-control" style="max-width:200px;" value="' + ((state.voiceCdr.dateFrom || '').replace(' ', 'T')) + '" onchange="state.voiceCdr.dateFrom=normalizeCdrTime(this.value);state.voiceCdr.page=1">' +
                '<span class="text-secondary filter-sep" style="white-space:nowrap;">a (UTC-4)</span>' +
                '<input type="datetime-local" lang="es" step="1" class="form-control" style="max-width:200px;" value="' + ((state.voiceCdr.dateTo || '').replace(' ', 'T')) + '" onchange="state.voiceCdr.dateTo=normalizeCdrTime(this.value);state.voiceCdr.page=1">' +
                '<input type="text" class="form-control" style="max-width:120px;" placeholder="分机" value="' + escapeHtml(state.voiceCdr.ext || '') + '" onchange="state.voiceCdr.ext=this.value;state.voiceCdr.page=1">' +
                '<input type="text" class="form-control" style="max-width:140px;" placeholder="被叫号码" value="' + escapeHtml(state.voiceCdr.dest || '') + '" onchange="state.voiceCdr.dest=this.value;state.voiceCdr.page=1">' +
                '<select class="form-control" style="max-width:110px;" data-ui onchange="state.voiceCdr.direccion=this.value;state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">' +
                '<option value="">方向:全部</option><option value="2"' + (state.voiceCdr.direccion === '2' ? ' selected' : '') + '>呼出</option><option value="1"' + (state.voiceCdr.direccion === '1' ? ' selected' : '') + '>呼入</option></select>' +
                '<select class="form-control" style="max-width:120px;" data-ui onchange="state.voiceCdr.metodo=this.value;state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">' +
                '<option value="">类型:全部</option>' +
                ['1', '2', '3', '4', '5', '6'].map(function (m) {
                    var sel = state.voiceCdr.metodo === m ? ' selected' : '';
                    return '<option value="' + m + '"' + sel + '>' + (VOICE_CDR_METHOD_LABEL[m] || m) + '</option>';
                }).join('') + '</select>' +
                '<select class="form-control" style="max-width:110px;" onchange="state.voiceCdr.answered=this.value;state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">' +
                '<option value="">接通:全部</option><option value="si"' + (state.voiceCdr.answered === 'si' ? ' selected' : '') + '>已接通</option><option value="no"' + (state.voiceCdr.answered === 'no' ? ' selected' : '') + '>未接通</option></select>' +
                '<button class="btn btn-primary btn-sm" onclick="state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">Filtrar</button>' +
                '<button class="btn btn-secondary btn-sm" onclick="setCdrToday();resetVoiceAccounts(state.voiceCdr);state.voiceCdr.ext=\'\';state.voiceCdr.dest=\'\';state.voiceCdr.answered=\'\';state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">Hoy</button>' +
                '<button class="btn btn-ghost btn-sm" onclick="setCdrToday();resetVoiceAccounts(state.voiceCdr);state.voiceCdr.ext=\'\';state.voiceCdr.dest=\'\';state.voiceCdr.answered=\'\';state.voiceCdr.direccion=\'\';state.voiceCdr.metodo=\'\';state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">Limpiar</button>' +
                '<button class="btn btn-ghost btn-sm" title="Refrescar" onclick="state.voiceCdr.forceRefresh=1;renderVoiceCdr(document.getElementById(\'page-content\'))">刷新</button>' +
                (data.can_export === false ? '' : '<button class="btn btn-primary btn-sm" id="voice-cdr-export-btn" onclick="voiceCdrExport()">导出 CSV</button>') +
                '</div></div>';

            function sc(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }
            var statsHtml = '<div class="stat-grid mb-4" style="display:flex;flex-wrap:wrap;gap:16px;">' +
                sc('话单总数', data.total, '#0EA5E9') +
                sc('本页呼出', outbound, '#2563EB') +
                sc('本页呼入', inbound, '#7C3AED') +
                sc('本页接通', answered, '#059669') +
                sc('本页通话时长', voiceCdrClock(pageDur), '#0F766E') +
                '</div>';

            var loggedIn = !!(state.user && state.user.id);
            var rows = records.length === 0
                ? '<tr><td colspan="' + (voiceAccountView() ? 13 : 11) + '" class="text-center text-secondary" style="padding:32px;">该时间范围 / 筛选条件下无呼叫记录</td></tr>'
                : records.map(function (r) {
                    var dir = VOICE_CDR_DIR_LABEL[String(r.direccion)] || r.direccion || '-';
                    var method = VOICE_CDR_METHOD_LABEL[String(r.metodo)] || r.metodo || '-';
                    var ops = '';
                    if (r.grabacion && loggedIn) {
                        // encodeURIComponent 不转义单引号，须再替换一次以保证 onclick 字符串安全
                        var g = window.encodeURIComponent(r.grabacion).replace(/'/g, '%27');
                        var c = window.encodeURIComponent(data.country || state.voiceCdr.country || '').replace(/'/g, '%27');
                        ops = '<div style="display:flex;gap:6px;white-space:nowrap;">' +
                            '<button class="btn btn-secondary btn-sm" title="下载录音" onclick="voiceCdrDownloadRecord(decodeURIComponent(\'' + g + '\'), decodeURIComponent(\'' + c + '\'), this)">下载</button>' +
                            '<button class="btn btn-primary btn-sm" title="播放录音" onclick="voiceCdrPlayRecord(decodeURIComponent(\'' + g + '\'), decodeURIComponent(\'' + c + '\'))">播放</button>' +
                            '</div>';
                    } else if (r.grabacion && !loggedIn) {
                        ops = '<span class="text-secondary text-sm" title="Inicia sesion para escuchar la grabacion">录音</span>';
                    } else {
                        ops = '<span class="text-secondary text-sm">-</span>';
                    }
                    // 未接通的应答时间留空；通话时长用 billsec（未接通显示 - ）
                    var talkTxt = (Number(r.duracion_seg) > 0) ? voiceCdrClock(r.duracion_seg) : '-';
                    return '<tr>' +
                        '<td>' + escapeHtml(r.destinatario || '-') + '</td>' +
                        '<td>' + escapeHtml(r.caller || '-') + '</td>' +
                        '<td>' + escapeHtml(r.extension || '-') + '</td>' + voiceAccountCells(r) +
                        '<td data-ui>' + escapeHtml(dir) + '</td>' +
                        '<td data-ui>' + escapeHtml(method) + '</td>' +
                        '<td class="text-sm" style="white-space:nowrap;">' + escapeHtml(r.inicio || '-') + '</td>' +
                        '<td class="text-sm" style="white-space:nowrap;">' + escapeHtml(r.respuesta || '') + '</td>' +
                        '<td class="text-sm" style="white-space:nowrap;">' + escapeHtml(r.fin || '-') + '</td>' +
                        '<td style="text-align:right;" class="text-sm">' + voiceCdrClock(r.espera_seg) + '</td>' +
                        '<td style="text-align:right;" class="text-sm">' + talkTxt + '</td>' +
                        '<td style="position:sticky;right:0;background:inherit;box-shadow:-2px 0 0 rgba(0,0,0,.05);z-index:2;">' + ops + '</td>' +
                        '</tr>';
                }).join('');

            // 数字分页 + 每页条数选择
            function pageNumBtn(p) {
                if (p < 1 || p > totalPages) return '';
                var active = p === (data.page || 1) ? ' style="background:var(--primary);color:#fff;border-color:var(--primary);"' : ' style="background:transparent;color:var(--ink);"';
                return '<button class="btn btn-secondary btn-sm page-num-btn" title="Pagina ' + p + '"' + active + ' onclick="state.voiceCdr.page=' + p + ';renderVoiceCdr(document.getElementById(\'page-content\'))">' + p + '</button>';
            }
            var pageBtns = '';
            var curP = data.page || 1, lastP = totalPages;
            var winStart = Math.max(1, Math.min(curP - 2, lastP - 4)), winEnd = Math.min(lastP, winStart + 4);
            for (var pn = winStart; pn <= winEnd; pn++) pageBtns += pageNumBtn(pn);
            var perSel = '<select data-ui class="form-control" style="width:112px;display:inline-block;" onchange="state.voiceCdr.perPage=Number(this.value);state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">' +
                [10, 20, 50, 100].map(function (n) {
                    var sel = (state.voiceCdr.perPage || 10) === n ? ' selected' : '';
                    return '<option value="' + n + '"' + sel + '>' + n + ' / p&aacute;g</option>';
                }).join('') + '</select>';

            var truncWarn = data.truncated
                ? '<div class="alert alert-warning" style="margin:0 0 12px;font-size:13px;">数据已截断：运营商共 <strong>' + (data.provider_total || 0) + '</strong> 条，仅拉取展示前 <strong>' + (data.fetched || 0) + '</strong> 条（单次上限 ' + 50000 + '）。请缩小时间范围后重试，以保证统计与运营商后台一致。</div>'
                : '';
            var tableHtml = '<div class="card"><div class="card-header card-header-wrap"><h3 style="margin:0;">呼叫记录（' + (data.total || 0) + ' 条）</h3></div><div class="card-body">' + truncWarn + '<div class="table-container" style="overflow-x:auto;"><table style="min-width:1180px;font-size:12.5px;"><thead><tr>' +
                (voiceAccountView() ? VOICE_CDR_HEADERS.slice(0, 3).concat(VOICE_ACCOUNT_HEADERS, VOICE_CDR_HEADERS.slice(3)) : VOICE_CDR_HEADERS).map(function (h) { return '<th>' + h + '</th>'; }).join('') +
                '</tr></thead><tbody>' + rows + '</tbody></table></div>' +
                '<div class="pagination" style="padding:12px 4px 0;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">' +
                '<span class="text-secondary text-sm">' + data.total + ' 条 · 第 ' + data.page + ' / ' + totalPages + ' 页</span>' +
                '<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">' + perSel +
                (curP > 1 ? '<button class="btn btn-secondary btn-sm" onclick="state.voiceCdr.page=1;renderVoiceCdr(document.getElementById(\'page-content\'))">&laquo;</button><button class="btn btn-secondary btn-sm" onclick="state.voiceCdr.page=' + (curP - 1) + ';renderVoiceCdr(document.getElementById(\'page-content\'))">&lsaquo;</button>' : '') +
                pageBtns +
                (curP < lastP ? '<button class="btn btn-secondary btn-sm" onclick="state.voiceCdr.page=' + (curP + 1) + ';renderVoiceCdr(document.getElementById(\'page-content\'))">&rsaquo;</button><button class="btn btn-secondary btn-sm" onclick="state.voiceCdr.page=' + lastP + ';renderVoiceCdr(document.getElementById(\'page-content\'))">&raquo;</button>' : '') +
                '</div></div></div></div>';

            container.innerHTML = filterHtml + voiceSourceNotice(data) + statsHtml + tableHtml;
            watchReport(container,'voiceCdr',data, (next,quiet)=>renderVoiceCdr(container,next,quiet),
                trackVoiceInputs(container));
        } catch (err) { if (!pendingView?.isConnected) return;
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p><button class="btn btn-secondary" onclick="resetVoiceReport(\'voiceCdr\')">返回默认国家和今天</button></div>';
            if (err.syncState) watchReport(container,'voiceCdr',err,(next,quiet)=>renderVoiceCdr(container,next,quiet));
        }
    }

    // 通话统计 → 呼叫记录 详情跳转：重置筛选状态 + 预填日期/分机 + 切到 CDR 页
    function voiceCdrStatsDrillDown(fecha, ext, button) {
        var stats = state.voiceCdrStats || {};
        var resolvedCountry = stats.country || stats.resolvedCountry || '';
        state.voiceCdr = {
            page: 1,
            perPage: 10,
            total: 0,
            dateFrom: fecha + ' 00:00:00',
            dateTo: fecha + ' 23:59:59',
            ext: decodeURIComponent(ext || ''),
            dest: '',
            answered: '',
            direccion: '',
            metodo: '',
            teamId: button?.dataset.team || stats.teamId || '', accountId: button?.dataset.account || stats.accountId || '',
            country: resolvedCountry
        };
        if (location.hash === '#/voice-cdr') {
            navigateTo('voice-cdr');
        } else {
            location.hash = '#/voice-cdr';
        }
    }

    async function voiceCdrStatsExport() {
        var btn = document.getElementById('voice-cdr-stats-export-btn');
        var defaultHtml = btn ? btn.innerHTML : '';
        if (btn) { btn.disabled = true; btn.innerHTML = 'Exportando...'; }
        try {
            const st = state.voiceCdrStats.applied;
            if (!st) return;
            const qs = new URLSearchParams(st.query);
            for (const key of ['page','per_page','refresh']) qs.delete(key);
            qs.set('export', '1');
            await downloadCsvExport(voiceReportUrl('extension-stats', st, qs),
                'estadisticas_extensiones_' + (st.dateFrom || 'all') + '_' + (st.dateTo || 'all') + (st.ext ? '_' + st.ext : '') + '.csv');
        } catch (err) {
            showToast(err.message, 'error');
        } finally {
            if (btn) { btn.disabled = false; btn.innerHTML = defaultHtml; }
        }
    }

    async function renderVoiceCdrStats(container, mode='start', background=false) {
        if (!background) container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando estadisticas de extensiones...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            if (!state.voiceCdrStats) state.voiceCdrStats = withToday({ ext: '', country: '' });
            var params = new URLSearchParams();
            if (state.voiceCdrStats.country) params.set('country', state.voiceCdrStats.country);
            if (state.voiceCdrStats.dateFrom) params.set('date_from', state.voiceCdrStats.dateFrom);
            if (state.voiceCdrStats.dateTo) params.set('date_to', state.voiceCdrStats.dateTo);
            if (state.voiceCdrStats.ext) params.set('ext', state.voiceCdrStats.ext.trim());
            if (state.voiceCdrStats.forceRefresh) params.set('refresh', '1');
            const query = params.toString();
            const st = state.voiceCdrStats;
            const applied = {query, dateFrom:st.dateFrom, dateTo:st.dateTo, ext:st.ext,
                             teamId:st.teamId, accountId:st.accountId};
            var data = await api(voiceReportUrl('extension-stats', applied, query), {headers:{'X-Report-Refresh':mode}});
            if (!pendingView?.isConnected) return;
            if (data.country) {
                const resolved = new URLSearchParams(applied.query);
                resolved.set('country', data.country);
                applied.query = resolved.toString();
            }
            st.applied = applied;
            state.voiceCdrStats.forceRefresh = 0;
            var rows = data.rows || [];
            // 记录后端实际生效的国家，供详情跳转携带（避免国家选择错误/串数据）
            state.voiceCdrStats.resolvedCountry = data.country || '';
            state.voiceCdrStats.country = state.voiceCdrStats.country || data.country || '';

            // 国家下拉（真实 Infinity 配置列表；默认 = 后端实际生效的国家）
            var countries = data.countries || [];
            var curCountry = state.voiceCdrStats.country || data.country || '';
            function countrySelectCdrStats() {
                var opts = '<option value="">(自动)</option>' + countries.map(function (c) {
                    var sel = c.country === curCountry ? ' selected' : '';
                    return '<option value="' + escapeHtml(c.country) + '"' + sel + '>' + escapeHtml(c.label) + '</option>';
                }).join('');
                return '<select class="form-control" style="max-width:150px;" onchange="resetVoiceAccounts(state.voiceCdrStats);state.voiceCdrStats.country=this.value;renderVoiceCdrStats(document.getElementById(\'page-content\'))">' + opts + '</select>';
            }

            // 汇总
            var total = 0, answered = 0, dur = 0, exts = {};
            rows.forEach(function (r) { total += r.total; answered += r.contestadas; dur += r.duracion_total_seg; if (r.extension) exts[r.extension] = 1; });
            var rate = total ? (answered * 100.0 / total).toFixed(1) : '0.0';

            function sc(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }
            var statsHtml = '<div class="stat-grid mb-4" style="display:flex;flex-wrap:wrap;gap:16px;">' +
                sc('分机数', Object.keys(exts).length, '#0EA5E9') +
                sc('总呼叫', total, '#2563EB') +
                sc('接通', answered, '#059669') +
                sc('未接通', total - answered, '#DC2626') +
                sc('接通率', rate + '%', '#D97706') +
                sc('总时长', voiceCdrClock(dur), '#0F766E') +
                '</div>';

            // 柱状图 (按分机聚合，最多前 15 个分机)
            var byExt = Object.create(null);
            rows.forEach(function (r) {
                if (!byExt[r.extension]) byExt[r.extension] = { total: 0, answered: 0 };
                byExt[r.extension].total += r.total;
                byExt[r.extension].answered += r.contestadas;
            });
            var extList = Object.keys(byExt).sort(function (a, b) { return byExt[b].total - byExt[a].total; }).slice(0, 15);
            var maxExt = Math.max.apply(null, extList.map(function (e) { return byExt[e].total; }).concat([1]));
            var bars = extList.map(function (e) {
                var b = byExt[e];
                var h = Math.round((b.total / maxExt) * 120);
                var ansH = Math.round((b.answered / maxExt) * 120);
                return '<div style="flex:1;min-width:26px;display:flex;flex-direction:column;align-items:center;gap:4px;" title="分机 ' + escapeHtml(e) + '：' + b.total + ' 次，接通 ' + b.answered + ' 次">' +
                    '<div class="text-secondary" style="font-size:10px;">' + b.total + '</div>' +
                    '<div style="width:22px;display:flex;flex-direction:column;justify-content:flex-end;height:130px;background:#F1F5F9;border-radius:4px 4px 0 0;overflow:hidden;">' +
                    '<div style="width:100%;height:' + ansH + 'px;background:linear-gradient(180deg,#059669,#34D399);"></div>' +
                    '<div style="width:100%;height:' + Math.max(h - ansH, 2) + 'px;background:linear-gradient(180deg,#F87171,#FCA5A5);"></div>' +
                    '</div>' +
                    '<div class="text-secondary" style="font-size:10px;max-width:44px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escapeHtml(e) + '</div></div>';
            }).join('');
            var chartHtml = '<div class="card mb-4"><div class="card-body"><h2 style="font-size:16px;font-weight:600;margin-bottom:4px;">分机呼叫量（前 15，绿=接通 红=未接通）</h2>' +
                '<div class="text-secondary text-sm mb-3">' + (data.date_from || '') + ' → ' + (data.date_to || '') + (state.voiceCdrStats.ext ? ' · 分机 ' + escapeHtml(state.voiceCdrStats.ext) : '') + '</div>' +
                (extList.length ? '<div style="display:flex;align-items:flex-end;gap:6px;min-height:160px;overflow-x:auto;padding-bottom:4px;">' + bars + '</div>' : '<div class="text-center text-secondary" style="padding:24px;">该时间范围无话单数据</div>') +
                '</div></div>';

            var filterHtml =
                '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">通话统计</h1>' +
                '<span class="badge header-badge" style="background:var(--ink);color:#fff;margin-left:8px;white-space:nowrap;">Zona horaria: Venezuela (UTC-4)</span>' +
                '<div class="text-secondary text-sm" style="margin-top:4px;width:100%;">口径：总数 = GetBill 话单（infra8linx 原始），接通 = <strong>answertime 非空</strong>（运营商接通，与 Infinity 后台一致），通话时长 = Σ billsec。</div>' +
                (data.country ? '<span class="badge header-badge" style="background:var(--primary);color:#fff;margin-left:8px;">' + escapeHtml(data.country) + '</span>' : '') +
                '<div class="filter-row filter-row-multi">' +
                countrySelectCdrStats() + voiceAccountFilters(data, 'voiceCdrStats') +
                '<input type="date" lang="es" class="form-control" value="' + (state.voiceCdrStats.dateFrom || '') + '" onchange="state.voiceCdrStats.dateFrom=this.value">' +
                '<span class="text-secondary filter-sep">a</span>' +
                '<input type="date" lang="es" class="form-control" value="' + (state.voiceCdrStats.dateTo || '') + '" onchange="state.voiceCdrStats.dateTo=this.value">' +
                '<input type="text" class="form-control" style="max-width:140px;" placeholder="分机" value="' + escapeHtml(state.voiceCdrStats.ext || '') + '" onchange="state.voiceCdrStats.ext=this.value">' +
                '<button class="btn btn-primary btn-sm" onclick="renderVoiceCdrStats(document.getElementById(\'page-content\'))">Filtrar</button>' +
                '<button class="btn btn-secondary btn-sm" onclick="state.voiceCdrStats.dateFrom=todayLocalStr();state.voiceCdrStats.dateTo=todayLocalStr();resetVoiceAccounts(state.voiceCdrStats);state.voiceCdrStats.ext=\'\';renderVoiceCdrStats(document.getElementById(\'page-content\'))">Hoy</button>' +
                '<button class="btn btn-ghost btn-sm" onclick="state.voiceCdrStats.dateFrom=state.voiceCdrStats.dateTo=todayLocalStr();resetVoiceAccounts(state.voiceCdrStats);state.voiceCdrStats.ext=\'\';renderVoiceCdrStats(document.getElementById(\'page-content\'))">Limpiar</button>' +
                '<button class="btn btn-ghost btn-sm" title="Refrescar" onclick="state.voiceCdrStats.forceRefresh=1;renderVoiceCdrStats(document.getElementById(\'page-content\'))">刷新</button>' +
                (data.can_export === false ? '' : '<button class="btn btn-primary btn-sm" id="voice-cdr-stats-export-btn" onclick="voiceCdrStatsExport()">导出 CSV</button>') +
                '</div></div>';

            var tRows = rows.length === 0
                ? '<tr><td colspan="' + (voiceAccountView() ? 11 : 9) + '" class="text-center text-secondary" style="padding:32px;">该时间范围 / 分机下无话单数据</td></tr>'
                : rows.map(function (r, i) {
                    var rateColor = r.tasa >= 80 ? '#059669' : (r.tasa >= 50 ? '#D97706' : '#DC2626');
                    // 详情 = 调到呼叫记录页，并预填该行日期 + 分机
                    var extq = encodeURIComponent(r.extension || '').replace(/'/g, '%27');
                    return '<tr>' +
                        '<td class="text-secondary">' + (i + 1) + '</td>' +
                        '<td>' + escapeHtml(r.fecha) + '</td>' +
                        '<td>' + escapeHtml(r.extension) + '</td>' + voiceAccountCells(r) +
                        '<td style="text-align:right;">' + r.total + '</td>' +
                        '<td style="text-align:right;color:#059669;font-weight:600;">' + r.contestadas + '</td>' +
                        '<td style="text-align:right;color:#DC2626;">' + r.no_contestadas + '</td>' +
                        '<td style="text-align:right;color:' + rateColor + ';font-weight:600;">' + r.tasa.toFixed(2) + '%</td>' +
                        '<td style="text-align:right;">' + r.duracion_total_seg + ' s <span class="text-secondary text-sm">(' + voiceCdrClock(r.duracion_total_seg) + ')</span></td>' +
                        '<td><button class="btn btn-secondary btn-sm" data-team="' + escapeHtml(String(r.team_id || (r.binding ? 'none' : ''))) + '" data-account="' + escapeHtml(String(r.account_id || r.binding || '')) + '" onclick="voiceCdrStatsDrillDown(\'' + r.fecha + '\',\'' + extq + '\',this)">详情</button></td>' +
                        '</tr>';
                }).join('');
            var truncWarn = data.truncated
                ? '<div class="alert alert-warning" style="margin:0 0 12px;font-size:13px;">数据已截断：运营商共 <strong>' + (data.provider_total || 0) + '</strong> 条话单，仅拉取前 <strong>' + (data.fetched || 0) + '</strong> 条（单次上限 ' + 50000 + '）。请缩小时间范围后重试，否则统计可能与运营商后台不一致。</div>'
                : '';
            var tableHtml = '<div class="card"><div class="card-header card-header-wrap"><h3 style="margin:0;">通话统计（按日期和分机汇总）</h3><span class="badge header-badge" style="background:var(--primary);color:#fff;">' + rows.length + ' 行</span></div><div class="card-body">' + truncWarn + '<div class="table-container"><table><thead><tr>' +
                '<th>No</th><th>日期</th><th>分机号码</th>' + (voiceAccountView() ? '<th>所属团队</th><th>员工账户</th>' : '') + '<th style="text-align:right;">呼叫总数</th><th style="text-align:right;">已接通</th><th style="text-align:right;">未接通</th><th style="text-align:right;">接通率</th><th style="text-align:right;">通话总时长</th><th style="text-align:center;">操作</th>' +
                '</tr></thead><tbody>' + tRows + '</tbody></table></div></div></div>';

            container.innerHTML = filterHtml + voiceSourceNotice(data) + statsHtml + chartHtml + tableHtml;
            watchReport(container,'voiceCdrStats',data, (next,quiet)=>renderVoiceCdrStats(container,next,quiet),
                trackVoiceInputs(container));
        } catch (err) { if (!pendingView?.isConnected) return;
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p><button class="btn btn-secondary" onclick="resetVoiceReport(\'voiceCdrStats\')">返回默认国家和今天</button></div>';
            if (err.syncState) watchReport(container,'voiceCdrStats',err,(next,quiet)=>renderVoiceCdrStats(container,next,quiet));
        }
    }

    // ============================================================
    // Monitoreo de Voz - voice channel health dashboard
    // ============================================================
    var _voiceMonitorTimer = null;

    async function renderVoiceMonitor(container) {
        if (_voiceMonitorTimer) { clearInterval(_voiceMonitorTimer); _voiceMonitorTimer = null; }
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando monitoreo...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            var data = await api('/api/voice/monitor');
            if (!pendingView?.isConnected) return;
            var t = data.today || {};
            var stale = data.stale || [];
            var cb = data.callback || {};
            var cutoff = (data.stale_cutoff_minutes || 15);

            function sc(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }
            var noAns = (t.no_answer || 0) + (t.busy || 0) + (t.failed || 0) + (t.canceled || 0);
            var statsHtml = '<div class="stat-grid mb-4" style="display:flex;flex-wrap:wrap;gap:16px;">' +
                sc('总呼叫', t.total || 0, '#2563EB') +
                sc('接通', t.completed || 0, '#059669') +
                sc('未接通', noAns, '#DC2626') +
                sc('接通率', (t.success_rate || 0) + '%', '#D97706') +
                sc('总通话时长', voiceCdrClock(t.talk_secs || 0), '#0F766E') +
                sc('挂起未回单(>' + cutoff + 'min)', stale.length, stale.length ? '#DC2626' : '#059669') +
                '</div>';

            // Callback liveness card
            var cbColor = cb.count_24h ? '#059669' : '#DC2626';
            var cbAlarm = stale.length
                ? '<div class="alert alert-danger" style="margin-top:10px;font-size:13px;"><strong>' + stale.length + ' 条呼叫超过 ' + cutoff + ' 分钟未收到最终话单</strong>：多半是配置的回调地址没生效（Infinity 后台回单地址）、坐席未接或发呼号码未通。点击右侧挂起列表逐条核查。</div>'
                : '<div class="alert alert-success" style="margin-top:10px;font-size:13px;">最近 ' + cutoff + ' 分钟内无挂起呼叫，话单链路正常。</div>';
            var cbHtml = '<div class="card mb-4"><div class="card-body">' +
                '<div class="flex-between" style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">' +
                '<h2 style="font-size:16px;font-weight:600;margin:0;">Callback 链路</h2>' +
                '<div style="display:flex;gap:24px;font-size:13px;">' +
                '<span>24h 回调次数: <strong style="color:' + cbColor + ';">' + cb.count_24h + '</strong></span>' +
                '<span>最近到达: <strong>' + escapeHtml(cb.last_at || '从未收到') + '</strong> (' + escapeHtml(cb.last_action || 'voice_cdr') + ')</span>' +
                '</div></div>' + cbAlarm + '</div></div>';

            // Per-country badge cards
            var ccs = (data.countries || []).map(function (c) {
                var badge = c.configured
                    ? '<span class="badge badge-green">Configurada</span>'
                    : '<span class="badge badge-yellow">No configurada</span>';
                return '<div class="card mb-4"><div class="card-body" style="display:flex;align-items:center;gap:16px;flex-wrap:wrap;">' +
                    '<div style="min-width:110px;"><span class="badge badge-blue">' + escapeHtml((c.country || '').toUpperCase()) + '</span> ' + badge + '</div>' +
                    '<div style="display:flex;gap:24px;font-size:13px;">' +
                    '<span>今日 <strong>' + c.total + '</strong></span>' +
                    '<span>接通 <strong style="color:#059669;">' + c.completed + '</strong></span>' +
                    (c.stuck ? '<span>挂起 <strong style="color:#DC2626;">' + c.stuck + '</strong></span>' : '') +
                    '</div>' +
                    '</div></div>';
            }).join('') || '<div class="empty-state"><h3>Sin configuracion de voz</h3><p>Agrega una configuracion por pais en Configuracion de APIs.</p></div>';

            // Stale pending list
            var staleRows = stale.length === 0
                ? '<tr><td colspan="7" class="text-center text-secondary" style="padding:28px;">无挂起呼叫</td></tr>'
                : stale.map(function (r) {
                    return '<tr>' +
                        '<td>#' + r.id + '</td>' +
                        '<td>' + escapeHtml(r.phone || '') + '</td>' +
                        '<td>' + getVoiceStatusBadge(r.status) + '</td>' +
                        '<td>' + escapeHtml(r.extnumber || '') + '</td>' +
                        '<td>' + escapeHtml((r.country || '').toUpperCase()) + '</td>' +
                        '<td>' + escapeHtml(r.initiated_at || '-') + '</td>' +
                        '<td style="color:' + (r.minutes > cutoff ? '#DC2626' : '#D97706') + ';font-weight:600;">' + (r.minutes < 0 ? '-' : r.minutes + ' min') + '</td>' +
                        '</tr>';
                }).join('');
            var staleHtml = '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">挂起呼叫（超过 ' + cutoff + ' 分钟未回单）</h3><span class="badge header-badge" style="background:' + (stale.length ? '#DC2626' : 'var(--primary)') + ';color:#fff;">' + stale.length + '</span></div>' +
                '<div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>ID</th><th>号码</th><th>状态</th><th>分机</th><th>国家</th><th>发起时间</th><th>已滞留</th>' +
                '</tr></thead><tbody>' + staleRows + '</tbody></table></div></div></div>';

            container.innerHTML =
                '<div class="flex-between mb-4" style="display:flex;align-items:center;flex-wrap:wrap;gap:10px;">' +
                '<h1 style="font-size:22px;font-weight:700;">Monitoreo de Voz</h1>' +
                '<div style="display:flex;gap:8px;">' +
                '<button class="btn btn-outline btn-sm" onclick="renderVoiceMonitor(document.getElementById(\'page-content\'))">Refrescar</button>' +
                '</div></div>' +
                statsHtml + cbHtml + '<div class="mb-4"><h2 style="font-size:16px;font-weight:600;margin-bottom:8px;">Paises</h2>' + ccs + '</div>' + staleHtml;

            // Auto-refresh every 20 s while the page is visible.
            _voiceMonitorTimer = setInterval(function () {
                if (!document.body.contains(container)) { clearInterval(_voiceMonitorTimer); _voiceMonitorTimer = null; return; }
                if ((window.location.hash || '').indexOf('voice-monitor') === -1) { clearInterval(_voiceMonitorTimer); _voiceMonitorTimer = null; return; }
                renderVoiceMonitor(container);
            }, 20000);
        } catch (err) { if (!pendingView?.isConnected) return;
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
        }
    }
    function _voiceCallbackUrlsHtml(c) {
        function row(label, url) {
            return '<div style="display:flex;gap:8px;align-items:center;">' +
                '<span style="flex-shrink:0;font-weight:600;min-width:150px;">' + label + '</span>' +
                '<code style="flex:1;word-break:break-all;font-size:12px;">' + escapeHtml(url || '') + '</code>' +
                '<button type="button" class="btn btn-outline" style="padding:2px 10px;font-size:12px;flex-shrink:0;white-space:nowrap;" onclick="copySmsContent(\'' + (url || '') + '\', this)">Copiar</button>' +
                '</div>';
        }
        return '<div class="alert alert-info" style="margin-top:0;font-size:13px;">' +
            '<strong>Direcciones de callback</strong> — config&#250;relas en Infinity para este pa&#237;s (cada pa&#237;s con sus propias direcciones):' +
            '<div style="margin-top:6px;display:flex;flex-direction:column;gap:6px;">' +
            row('CDR (registro):', c.callback_url) +
            row('Estado (tiempo real):', c.status_callback_url) +
            '</div></div>';
    }

    function _voiceConfigCardHtml(c, standalone = false) {
        var label = VOICE_COUNTRY_LABELS[c.country] || c.name || c.country;
        var statusBadge = c.configured
            ? '<span class="badge badge-green">Configurada</span>'
            : '<span class="badge badge-yellow">No configurada</span>';
        return '' +
            '<div class="card mb-3" data-vc-id="' + c.id + '">' +
              '<div class="card-header" style="display:flex;align-items:center;gap:10px;">' +
                '<h3 translate="no" style="margin:0;">' + escapeHtml(c.name || label) + ' <span class="badge badge-blue">' + escapeHtml((c.country || '').toUpperCase()) + '</span></h3>' +
                '<span style="margin-left:auto;">' + statusBadge + '</span>' +
              '</div>' +
              '<div class="card-body">' +
                _voiceCallbackUrlsHtml(c) +
                '<form onsubmit="saveVoiceConfig(event, ' + c.id + ')">' +
                  '<div class="form-grid">' +
                    '<div class="form-group"><label>URL de la API</label><input type="text" name="api_domain" value="' + escapeHtml(c.api_domain || '') + '" placeholder="host:puerto (ej: mex.infin8link.com:4434)"></div>' +
                    '<div class="form-group"><label>AppID</label><input type="text" name="voice_appid" value="' + escapeHtml(c.voice_appid || '') + '" placeholder="AppID autorizado"></div>' +
                    '<div class="form-group"><label>AccessKey</label><input type="password" name="voice_accesskey" placeholder="' + (c.has_accesskey ? '******** (configurada - dejar vacia para conservar)' : 'AccessKey autorizada') + '"></div>' +
                    '<div class="form-group"><label>Numero remitente / DID (disnumber)</label><input type="text" name="from_number" value="' + escapeHtml(c.from_number || '') + '" placeholder="Ej. 528332613611 (dejar vacio = aleatorio)"></div>' +
                    '<div class="form-group"><label>Prefijo de marcado (dest_prefix)</label><input type="text" name="dest_prefix" value="' + escapeHtml(c.dest_prefix || '') + '" placeholder="Ej. Mexico movil: 521 / vacio = 52 nacional"></div>' +
                  '</div>' +
                (standalone ? (
                          '<div class="alert alert-danger" style="font-size:13px;margin-top:4px;"><strong>Importante:</strong> el numero remitente (disnumber) debe ser un <strong>DID real asignado por Infinity</strong> en formato internacional (<code>52</code> + 10 digitos para Mexico, ej. <code>528332613611</code>). <strong>Nunca</strong> ponga aqui un numero de extension interno (402079xxx): Infinity aceptara el comando MakeCall pero no conectara la llamada ni devolvera CDR (la llamada se queda en &quot;Iniciada&quot;). Dejelo vacio para que Infinity asigne uno aleatorio.</div>' +
                          '<div class="alert alert-warning" style="font-size:13px;margin-top:4px;"><strong>Prefijo de marcado:</strong> se antepone al numero (sin el codigo del pais) en cada llamada. Mexico movil usa <code>521</code>, fijo/linea usa <code>52</code> (deje vacio si su troncal ya enruta con 52). Si Infinity devuelve "destnumber no coincide", ajuste este valor.</div>' +
                          '<div class="alert alert-warning" style="font-size:13px;margin-top:4px;"><strong>Infinity</strong> (infin8linx) <strong>MakeCall</strong> conecta primero la extension del agente con el numero destino (click-to-call); no es un broadcast TTS. El guion lo lee el agente. Las extensiones se gestionan por separado en la pagina <a href="#/extensions">Extensiones</a>.</div>'
                ) : '') +
                  '<div class="flex gap-2 mt-3">' +
                    '<button type="submit" class="btn btn-primary">Guardar</button>' +
                    '<button type="button" class="btn btn-secondary" onclick="testVoiceConfig(' + c.id + ', \'' + escapeHtml(c.country || '') + '\')">Probar conexion</button>' +
                  '</div>' +
                  '<div class="vc-result mt-3"></div>' +
                '</form>' +
              '</div>' +
            '</div>';
    }

    async function addVoiceConfigForCountry(country, countryLabel) {
        if (!panelConfirm('Crear la configuracion de Voz (Infinity) para ' + countryLabel + ' (' + country + ')?')) return;
        try {
            await api('/api/config/voice', { method: 'POST', body: { name: countryLabel, country: country.toLowerCase() } });
            showToast('Configuracion de Voz creada', 'success');
            refreshConfigPage();
        } catch (err) { showToast(err.message, 'error'); }
    }

    async function renderVoiceConfig(container) {
        container.innerHTML = loadingHtml();
        try {
            var res = await api('/api/config/voice');
            var configs = res.configs || [];
            var anyConfigured = configs.some(c => c.configured);
            var cards = configs.map(c => _voiceConfigCardHtml(c, true)).join('');

            container.innerHTML =
                '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Configuracion de Voz (电呼)</h1></div>' +
                '<div class="card mb-4"><div class="card-body"><div class="alert alert-info" style="margin:0;">Proveedor unico: <strong>Infinity</strong> (infin8linx, click-to-call por extension). Cada pais (Mexico/Colombia/Peru) tiene su propia configuracion, igual que las API SMS. ' + (anyConfigured ? '' : 'Mientras no se configuren credenciales validas, las llamadas quedan deshabilitadas.') + ' Los agentes de un pais usan automaticamente su configuracion y su pool de extensiones.</div></div></div>' +
                cards +
                '<div class="flex gap-2 mt-2"><a class="btn btn-outline" href="#/extensions">Gestionar Extensiones</a></div>';
        } catch (e) {
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(e.message) + '</p></div>';
        }
    }

    async function saveVoiceConfig(event, configId) {
        event.preventDefault();
        var form = event.target;
        var result = form.closest('.card').querySelector('.vc-result');
        var fromNumber = form.from_number.value.trim();
        if (fromNumber && /^40207\d+/.test(fromNumber)) {
            result.innerHTML = '<div class="alert alert-error">El numero remitente (disnumber) no puede ser una extension interna (402079xxx). Debe ser un DID real de Infinity (ej. 528332613611), o dejelo vacio.</div>';
            return;
        }
        var body = {
            name: form.closest('.card').querySelector('h3').childNodes[0].textContent.trim(),
            api_domain: form.api_domain.value.trim(),
            voice_appid: form.voice_appid.value.trim(),
            from_number: fromNumber,
            dest_prefix: form.dest_prefix ? form.dest_prefix.value.trim() : ''
        };
        if (form.voice_accesskey.value) body.voice_accesskey = form.voice_accesskey.value;
        try {
            var res = await api('/api/config/voice/' + configId, { method: 'PUT', body: body });
            result.innerHTML = '<div class="alert alert-success">' + escapeHtml(res.message || 'Guardado') + '</div>';
            // Update the status badge in-place so the configured state reflects the
            // saved credentials immediately (no page reload needed).
            var badge = form.closest('.card').querySelector('.card-header .badge-green, .card-header .badge-yellow');
            if (badge) {
                if (res.configured) {
                    badge.className = 'badge badge-green';
                    badge.textContent = 'Configurada';
                } else {
                    badge.className = 'badge badge-yellow';
                    badge.textContent = 'No configurada';
                }
            }
        } catch (e) {
            result.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>';
        }
    }

    async function testVoiceConfig(configId, country) {
        var card = document.querySelector('.card[data-vc-id="' + configId + '"]');
        var result = card ? card.querySelector('.vc-result') : null;
        if (result) result.innerHTML = '<div class="text-secondary">Probando conexion...</div>';
        try {
            var res = await api('/api/config/voice/test', { method: 'POST', body: { config_id: configId } });
            if (result) result.innerHTML = '<div class="alert alert-success">OK: ' + escapeHtml(res.message || 'Conectado') + '</div>';
        } catch (e) {
            if (result) result.innerHTML = '<div class="alert alert-error">Fallo: ' + escapeHtml(e.message) + '</div>';
        }
    }

    return {
        renderVoiceCdr, renderVoiceCdrStats, renderVoiceMonitor, renderVoiceConfig, _voiceConfigCardHtml,
        voiceCdrPlayRecord, voiceCdrDownloadRecord,
        handlers: {
            addVoiceConfigForCountry, changeVoiceAccount, normalizeCdrTime, renderVoiceCdr,
            renderVoiceCdrStats, renderVoiceMonitor, resetVoiceAccounts, resetVoiceReport,
            saveVoiceConfig, setCdrToday, testVoiceConfig, voiceCdrExport,
            voiceCdrStatsDrillDown, voiceCdrStatsExport
        }
    };
}
