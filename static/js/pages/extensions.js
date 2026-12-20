import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';
import { escapeHtml } from '../core/format.js';
import { changeVoiceAccount, voiceAccountCells, voiceAccountFilters, voiceAccountView, voiceReportUrl, voiceSourceNotice } from './voice-filters.js';

export function createPage({ panelConfirm, showToast, watchReport }) {
    // ============================================================
    // Extensions (分机号) management page - admin only
    // ============================================================

    var EXT_COUNTRIES = [
        { code: 'mx', label: 'Mexico' },
        { code: 'co', label: 'Colombia' },
        { code: 'pe', label: 'Peru' },
        { code: 'ar', label: 'Argentina' }
    ];
    var extState = { country: 'mx', data: null };

    function renderExtensions(content) {
        content.innerHTML =
            '<div class="flex-between" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:4px;">' +
                '<h1 style="margin:0;">分机账号（Extensiones）</h1>' +
                '<span class="badge header-badge" style="background:var(--ink);color:#fff;white-space:nowrap;">Zona horaria: Venezuela (UTC-4)</span>' +
            '</div>' +
            '<p style="color:var(--text-secondary);margin-bottom:16px;">Gestion del pool de extensiones Infinity por pais：extension libre / asignada y fecha de alta (hora Venezuela).</p>' +
            '<div style="display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap;">' +
                '<a class="btn btn-outline btn-sm" href="#/extension-stats">Ver estadisticas de extensiones (话务统计)</a>' +
            '</div>' +
            '<div class="card" style="padding:0;overflow:hidden;">' +
                '<div style="display:flex;gap:4px;padding:12px 16px;border-bottom:1px solid var(--border);flex-wrap:wrap;">' +
                    EXT_COUNTRIES.map(function(c) {
                        return '<button type="button" data-exttab="' + c.code + '" class="btn btn-' + (c.code === extState.country ? 'primary' : 'ghost') + '" style="min-width:130px;">' + c.label + '</button>';
                    }).join('') +
                    '<button type="button" class="btn btn-ghost" style="margin-left:auto;" title="Refrescar" onclick="loadExtensions()">刷新</button>' +
                '</div>' +
                '<div id="ext-body" style="padding:20px;"><div class="loading">Cargando...</div></div>' +
            '</div>';
        content.querySelectorAll('[data-exttab]').forEach(function(btn) {
            btn.addEventListener('click', function() {
                extState.country = btn.dataset.exttab;
                renderExtensions(content);
            });
        });
        loadExtensions();
    }

    // ============================================================
    // 分机话务统计（独立页 #/extension-stats）：呼叫次数/接通率/时长/最后通话(VE)
    // ============================================================
    function renderExtensionStats(content) {
        if (!state.voiceSummary || state.voiceSummary.country !== extState.country) {
            state.voiceSummary = {country: extState.country};
        }
        content.innerHTML =
            '<div class="flex-between" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:4px;">' +
                '<h1 style="margin:0;">分机话务统计（Estadisticas de Extensiones）</h1>' +
                '<span class="badge header-badge" style="background:var(--ink);color:#fff;white-space:nowrap;">Zona horaria: Venezuela (UTC-4)</span>' +
            '</div>' +
            '<p style="color:var(--text-secondary);margin-bottom:4px;">Actividad de hoy en Venezuela. Total: registros GetBill de Infinity. Conectadas: answertime con valor. Duración: suma de billsec.</p>' +
            '<p style="color:var(--text-secondary);margin-bottom:16px;font-size:12px;">注：Infinity 后台的注册状态/分机密码/注册节点为运营商私有字段（API 不可得），本视图以话单活跃度近似（今日有呼叫=活跃）。</p>' +
            '<div style="display:flex;gap:8px;margin-bottom:16px;flex-wrap:wrap;">' +
                (state.user?.role === 'data_agent' ? '' : '<a class="btn btn-outline btn-sm" href="#/extensions">Volver a cuentas de extension (分机账号)</a>') +
            '</div>' +
            '<div class="card" style="padding:0;overflow:hidden;">' +
                '<div style="display:flex;gap:4px;padding:12px 16px;border-bottom:1px solid var(--border);flex-wrap:wrap;">' +
                    EXT_COUNTRIES.map(function(c) {
                        return '<button type="button" data-exttab="' + c.code + '" class="btn btn-' + (c.code === extState.country ? 'primary' : 'ghost') + '" style="min-width:130px;">' + c.label + '</button>';
                    }).join('') +
                    '<button type="button" class="btn btn-ghost" style="margin-left:auto;" onclick="state.voiceSummary.forceRefresh=1;renderExtensionStats(document.getElementById(\'page-content\'))">刷新</button>' +
                '</div>' +
                '<div id="extension-summary-body" style="padding:20px;"><div class="loading">Cargando...</div></div>' +
            '</div>';
        content.querySelectorAll('[data-exttab]').forEach(function(btn) {
            btn.addEventListener('click', function() {
                extState.country = btn.dataset.exttab;
                renderExtensionStats(content);
            });
        });
        loadExtensionSummary();
    }

    // 截图①：话单分机（按 CDR 实时聚合的活跃分机视图）
    function loadExtensionSummary(mode='start') {
        var target = document.getElementById('extension-summary-body');
        var st = state.voiceSummary;
        var params = new URLSearchParams({country: st.country});
        if (st.forceRefresh) { params.set('refresh', '1'); st.forceRefresh = 0; }
        var url = voiceReportUrl('extension-summary', st, params);
        if (!target) return;
        const token = Symbol();
        target.refreshToken = token;
        api(url,{headers:{'X-Report-Refresh':mode}}).then(function(d) {
            if (target.refreshToken !== token || target !== document.getElementById('extension-summary-body')) return;
            renderExtensionSummaryBody(d);
            watchReport(target,'voiceSummary',d,loadExtensionSummary);
        }).catch(function(e) {
            var body = document.getElementById('extension-summary-body');
            if (body && body === target && target.refreshToken === token) {
                body.innerHTML = '<div class="alert alert-danger">' + escapeHtml(e.message || 'Error al cargar') + '</div>';
                if (e.syncState) watchReport(target,'voiceSummary',e,loadExtensionSummary);
            }
        });
    }

    function renderExtensionSummaryBody(d) {
        var body = document.getElementById('extension-summary-body');
        if (!body) return;
        var showAccounts = voiceAccountView();
        var rows = (d.rows || []).map(function(r, i) {
            var rateColor = r.tasa >= 60 ? '#059669' : '#D97706';
            return '<tr>' +
                '<td class="text-secondary">' + (i + 1) + '</td>' +
                '<td style="font-weight:600;">' + escapeHtml(r.extension) + '</td>' +
                voiceAccountCells(r) +
                '<td style="text-align:right;">' + r.total + '</td>' +
                '<td style="text-align:right;color:#059669;font-weight:600;">' + r.contestadas + '</td>' +
                '<td style="text-align:right;color:#DC2626;">' + r.no_contestadas + '</td>' +
                '<td style="text-align:right;color:' + rateColor + ';font-weight:600;">' + r.tasa.toFixed(2) + '%</td>' +
                '<td style="text-align:right;">' + r.duracion_total_seg + ' s</td>' +
                '<td style="text-align:right;">' + r.today_total + '</td>' +
                '<td style="text-align:right;">' + r.recorded_count + '</td>' +
                '<td class="text-sm">' + escapeHtml(r.last_active || '-') + '</td>' +
            '</tr>';
        }).join('');
        function countExt(test) {
            return new Set((d.rows || []).filter(r => r.extension && test(r)).map(r => r.extension)).size;
        }
        var activeToday = countExt(r => r.today_total > 0);
        var noRec = countExt(r => r.recorded_count > 0);
        var truncWarn = d.truncated
            ? '<div class="alert alert-warning" style="margin-bottom:12px;font-size:13px;">数据已截断：运营商共 <strong>' + (d.provider_total || 0) + '</strong> 条话单，仅拉取前 <strong>' + (d.fetched || 0) + '</strong> 条（单次上限 ' + 50000 + '）。请缩小时间范围后重试，否则汇总可能与运营商后台不一致。</div>'
            : '';
        body.innerHTML =
            (showAccounts ? '<div class="filter-row filter-row-multi mb-3">' +
                voiceAccountFilters(d, 'voiceSummary') +
                '<button type="button" class="btn btn-ghost btn-sm" onclick="changeVoiceAccount(\'voiceSummary\',\'teamId\',\'\')">清空筛选</button></div>' : '') +
            voiceSourceNotice(d) + truncWarn +
            '<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:16px;">' +
                '<div class="stat-mini"><div class="stat-num">' + countExt(() => true) + '</div><div class="stat-label">分机总数</div></div>' +
                '<div class="stat-mini"><div class="stat-num" style="color:var(--success);">' + activeToday + '</div><div class="stat-label">今日活跃</div></div>' +
                '<div class="stat-mini"><div class="stat-num" style="color:var(--primary);">' + noRec + '</div><div class="stat-label">有录音</div></div>' +
            '</div>' +
            '<div style="background:#EFF6FF;border:1px solid #BFDBFE;color:#1E40AF;border-radius:8px;padding:10px 14px;font-size:12.5px;line-height:1.6;margin-bottom:16px;">' +
                '统计日期：' + escapeHtml(d.date_from) + '（委内瑞拉时间 UTC−4，按呼叫开始时间）。' +
                'Infinity 后台的「注册状态/分机密码/注册节点」为运营商私密字段，无法经 API 读取，此处以话单活跃度近似（今日有呼叫 = 活跃）。' +
            '</div>' +
            '<div class="table-wrap"><table class="data-table"><thead><tr>' +
                '<th>No</th><th>分机号码</th>' + (showAccounts ? '<th>所属团队</th><th>员工账户</th>' : '') + '<th style="text-align:right;">总呼叫</th><th style="text-align:right;">已接通</th><th style="text-align:right;">未接通</th>' +
                '<th style="text-align:right;">接通率</th><th style="text-align:right;">总时长(秒)</th><th style="text-align:right;">今日呼叫</th><th style="text-align:right;">录音数</th><th>最后通话(VE)</th>' +
            '</tr></thead><tbody>' +
                (rows || '<tr><td colspan="' + (showAccounts ? 12 : 10) + '" style="text-align:center;color:var(--text-muted);padding:24px;">当前筛选条件下今日无通话记录。</td></tr>') +
            '</tbody></table></div>';
    }

    function loadExtensions() {
        const pending = extState.request = {};
        api('/api/extensions?country=' + encodeURIComponent(extState.country)).then(function(d) {
            if (pending !== extState.request || d.country !== extState.country) return;
            extState.data = d;
            renderExtensionsBody();
        }).catch(function(e) {
            if (pending !== extState.request) return;
            var body = document.getElementById('ext-body');
            if (body) body.innerHTML = '<div class="alert alert-danger">' + escapeHtml(e.message || 'Error al cargar') + '</div>';
        });
    }

    function renderExtensionsBody() {
        var body = document.getElementById('ext-body');
        if (!body || !extState.data) return;
        var d = extState.data;
        var rows = (d.extensions || []).map(function(e) {
            var assigned = e.status === 'assigned';
            var agent = assigned ? escapeHtml(e.agent_full_name || e.agent_username || ('#' + e.assigned_to)) : '';
            return '<tr>' +
                '<td style="font-weight:600;">' + escapeHtml(e.extnumber) + '</td>' +
                '<td>' + (e.has_password ? smsText('Guardada','已保存') : smsText('Sin cargar','未上传')) + '</td>' +
                '<td>' + (assigned
                    ? '<span class="badge badge-green">Asignada</span>'
                    : '<span class="badge badge-gray">Libre</span>') + '</td>' +
                '<td>' + (agent || '<span style="color:var(--text-muted);">—</span>') + '</td>' +
                '<td class="text-sm">' + escapeHtml(e.created_at_ve || '—') + '</td>' +
                '<td style="text-align:right;">' +
                    (assigned ? '' : '<button type="button" data-del="' + e.id + '" class="btn btn-ghost btn-sm" style="color:var(--danger);">Eliminar</button>') +
                '</td>' +
            '</tr>';
        }).join('');
        body.innerHTML =
            '<div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:16px;">' +
                '<div class="stat-mini"><div class="stat-num">' + d.total + '</div><div class="stat-label">Total</div></div>' +
                '<div class="stat-mini"><div class="stat-num" style="color:var(--success);">' + d.free + '</div><div class="stat-label">Libres</div></div>' +
                '<div class="stat-mini"><div class="stat-num" style="color:var(--primary);">' + d.assigned + '</div><div class="stat-label">Asignadas</div></div>' +
            '</div>' +

            '<div class="ext-upload-card">' +
                '<div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">' +
                    '<div>' +
                        '<div style="font-weight:600;font-size:15px;">Cargar extensiones para ' + escapeHtml(d.country_label) + '</div>' +
                        '<div style="font-size:12px;color:var(--text-secondary);margin-top:2px;">' + smsText('Excel (.xlsx), CSV, TXT. Una extensión por fila.', 'Excel (.xlsx)、CSV、TXT，每行一个分机。') + '</div>' +
                    '</div>' +
                    '<a href="/api/extensions/template" class="btn btn-ghost btn-sm" download>' +
                        '<i data-lucide="download"></i> Descargar plantilla' +
                    '</a>' +
                '</div>' +
                '<p>' + smsText('Plantilla Extension, Password. Use texto. Una clave nueva reemplaza la anterior. En blanco la conserva. Después, seleccione agentes en Usuarios para asignar extensiones pendientes.', '请用模板的 Extension、Password 两列，按文本填写。新密码覆盖旧密码，空白保留。补货后到用户页勾选员工，点击一键补分配分机。') + '</p>' +
                '<label id="ext-dropzone" class="ext-dropzone" for="ext-file">' +
                    '<input type="file" id="ext-file" accept=".xlsx,.xls,.csv,.txt,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv,text/plain" style="display:none;">' +
                    '<div class="ext-dropzone-inner">' +
                        '<i data-lucide="upload-cloud" style="width:32px;height:32px;"></i>' +
                        '<div style="font-weight:600;margin-top:8px;">Haga clic para seleccionar un archivo</div>' +
                        '<div style="font-size:12px;color:var(--text-secondary);">o arrastrelo aqui</div>' +
                    '</div>' +
                '</label>' +
                '<div id="ext-file-status" class="ext-file-status" style="display:none;"></div>' +
            '</div>' +

            '<details class="ext-manual">' +
                '<summary>' + smsText('Pegar solo números, sin contraseñas','手动粘贴仅限分机号，请勿粘贴密码') + '</summary>' +
                '<textarea id="ext-bulk" rows="4" style="width:100%;font-family:monospace;margin-top:10px;" placeholder="8001, 8002, 8003&#10;8004&#10;8005"></textarea>' +
                '<p style="font-size:12px;color:var(--text-secondary);margin:8px 0 12px;">Separe por comas, saltos de linea o espacios. Las extensiones duplicadas se omiten.</p>' +
                '<button type="button" id="ext-upload-btn" class="btn btn-primary">Subir extensiones</button>' +
            '</details>' +
            '<span id="ext-upload-result" style="display:inline-block;margin:12px 0;font-size:13px;"></span>' +

            '<div class="table-wrap">' +
                '<table class="data-table"><thead><tr>' +
                    '<th>Extension</th><th>' + smsText('Contraseña','分机密码') + '</th><th>Estado</th><th>Agente</th><th>Registrado (VE)</th><th style="text-align:right;">Acciones</th>' +
                '</tr></thead><tbody>' +
                    (rows || '<tr><td colspan="6" style="text-align:center;color:var(--text-muted);padding:24px;">No hay extensiones. Carguelas arriba.</td></tr>') +
                '</tbody></table>' +
            '</div>';

        // Icons in freshly injected markup
        if (window.lucide) { try { window.lucide.createIcons(); } catch (e) {} }

        wireExtensionsUpload(d.country);
        body.querySelectorAll('[data-del]').forEach(function(b) {
            b.addEventListener('click', function() { deleteExtension(b.dataset.del); });
        });
    }

    function wireExtensionsUpload(country) {
        var fileInput = document.getElementById('ext-file');
        var dropzone = document.getElementById('ext-dropzone');
        var fileStatus = document.getElementById('ext-file-status');
        if (!fileInput || !dropzone) return;

        function handleFile(file) {
            if (!file) return;
            if (fileStatus) {
                fileStatus.style.display = 'block';
                fileStatus.className = 'ext-file-status ext-status-uploading';
                fileStatus.textContent = 'Subiendo ' + file.name + '...';
            }
            var fd = new FormData();
            fd.append('file', file);
            fd.append('country', country);
            api('/api/extensions', { method: 'POST', body: fd }).then(function(d) {
                if (fileStatus) {
                    fileStatus.className = 'ext-file-status ext-status-ok';
                    var msg = 'Archivo: ' + file.name + ' — Agregadas: ' + d.added_count + ', duplicadas: ' + d.duplicate_count;
                    if (d.invalid_count) msg += ', invalidas: ' + d.invalid_count;
                    msg += smsText(' · Contraseñas guardadas ',' · 已保存密码 ') + d.password_count;
                    showToast(msg,'success');
                    fileStatus.textContent = msg;
                }
                fileInput.value = '';
                loadExtensions();
            }).catch(function(e) {
                if (fileStatus) {
                    fileStatus.className = 'ext-file-status ext-status-error';
                    fileStatus.textContent = 'Error: ' + (e.message || 'No se pudo subir el archivo');
                }
                fileInput.value = '';
            });
        }

        fileInput.addEventListener('change', function() {
            handleFile(fileInput.files && fileInput.files[0]);
        });
        ['dragenter', 'dragover'].forEach(function(evt) {
            dropzone.addEventListener(evt, function(e) { e.preventDefault(); e.stopPropagation(); dropzone.classList.add('dragover'); });
        });
        ['dragleave', 'dragend', 'drop'].forEach(function(evt) {
            dropzone.addEventListener(evt, function(e) { e.preventDefault(); e.stopPropagation(); dropzone.classList.remove('dragover'); });
        });
        dropzone.addEventListener('drop', function(e) {
            if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
                handleFile(e.dataTransfer.files[0]);
            }
        });

        var upBtn = document.getElementById('ext-upload-btn');
        if (upBtn) upBtn.addEventListener('click', uploadExtensions);
    }

    function uploadExtensions() {
        var ta = document.getElementById('ext-bulk');
        var result = document.getElementById('ext-upload-result');
        var raw = ta ? ta.value.trim() : '';
        if (!raw) { if (result) result.textContent = 'Escriba al menos una extension.'; return; }
        if (result) { result.style.color = 'var(--text-secondary)'; result.textContent = 'Subiendo...'; }
        api('/api/extensions', {
            method: 'POST',
            body: { country: extState.country, extensions: raw }
        }).then(function(d) {
            if (result) {
                result.style.color = 'var(--success)';
                result.textContent = 'Agregadas: ' + d.added_count + '. Duplicadas: ' + d.duplicate_count + (d.invalid_count ? '. Invalidas: ' + d.invalid_count : '');
            }
            if (ta) ta.value = '';
            loadExtensions();
        }).catch(function(e) {
            if (result) { result.style.color = 'var(--danger)'; result.textContent = e.message || 'Error'; }
        });
    }

    function deleteExtension(id) {
        if (!panelConfirm('Eliminar esta extension? Solo se pueden eliminar extensiones libres.')) return;
        api('/api/extensions/' + id, { method: 'DELETE' }).then(function() {
            loadExtensions();
        }).catch(function(e) { alert(e.message || 'Error al eliminar'); });
    }

    return {
        renderExtensionStats, renderExtensions,
        handlers: {
            changeVoiceAccount, renderExtensionStats, loadExtensions
        }
    };
}
