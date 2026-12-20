import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { escapeHtml, formatDate, todayLocalStr } from '../core/format.js';

export function createPage({
    changeReportDay, copySmsContent, downloadRecordsCsv, formatFullDate, getStatusBadge,
    loadRecordsFilters, loadingHtml, recordsExportButton, recordsPagination, renderAccessDenied,
    validRecordsSelection
}) {
    // Billed segment count for one SMS record. Multi-part (>1) is highlighted so
    // overlong Spanish messages that bill as 2 segments stand out; simulated
    // sends never reached the provider and are marked as non-billable.
    function smsSegmentsCell(r) {
        var isSim = r && r.api_msg && /simulado/i.test(r.api_msg);
        var parts = (r && (r.billed_segments !== undefined && r.billed_segments !== null))
            ? parseInt(r.billed_segments, 10) : NaN;
        if (isSim) return '<span class="text-secondary" style="font-size:11px;" title="Envio simulado, no se factura">sim.</span>';
        if (!isFinite(parts) || parts < 1) return '<span class="text-secondary">-</span>';
        if (parts > 1) return '<span style="display:inline-block;min-width:22px;padding:2px 8px;border-radius:999px;background:#FEF3C7;color:#B45309;font-weight:600;font-size:12px;" title="Mensaje concatenado: ' + parts + ' segmentos facturados">' + parts + '</span>';
        return '<span style="font-weight:600;color:#1E293B;">' + parts + '</span>';
    }

    function smsCharCountCell(r) {
        // SMS character count = Unicode code points of the sent content (see DATA_SPEC 1.5).
        var txt = (r && r.content) ? r.content : '';
        if (!txt) return '<span class="text-secondary">-</span>';
        var n = Array.from(txt).length;
        return '<span style="font-weight:500;color:#334155;" title="' + n + ' caracteres">' + n + '</span>';
    }

    function smsCopyButton(content) {
      var safe = escapeHtml(content || '').replace(/'/g, '&#39;').replace(/"/g, '&quot;');
      return ' <button type="button" class="btn btn-ghost btn-sm btn-icon" style="flex-shrink:0;padding:2px 4px;vertical-align:middle;" title="Copiar mensaje" onclick="copySmsContent(this.getAttribute(\'data-msg\'), this)" data-msg="' + safe + '"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button>';
    }

    // ============================================================
    // Records
    // ============================================================
    // Only carry adjacent-page hints for the same filters. CSV never uses them.
    async function smsRecordPage(params, view, pending) {
        const filters = new URLSearchParams(params);
        filters.delete('page');
        const key = filters.toString();
        const query = new URLSearchParams(params);
        const prev = view.smsCursor;
        const page = Number(params.get('page'));
        if (prev && prev.key === key && Math.abs(page - prev.page) === 1) {
            query.set('sms_cursor', page > prev.page ? 'after:' + prev.last : 'before:' + prev.first);
        }
        const data = await api('/api/sms/records?' + query.toString());
        if (pending.isConnected) {
            const anchor = row => row.id + ':' + row.retry_index;
            view.smsCursor = data.records.length ? {
                key, page, first: anchor(data.records[0]), last: anchor(data.records[data.records.length - 1])
            } : null;
        }
        return data;
    }

    async function renderRecords(container) {
        container.innerHTML = loadingHtml();
        const pending = container.firstElementChild;
        try {
            var params = new URLSearchParams({ page: state.records.page, per_page: state.records.perPage, scope: 'own' });
            if (state.records.status) params.set('status', state.records.status);
            if (state.records.dateFrom) params.set('date_from', state.records.dateFrom);
            if (state.records.dateTo) params.set('date_to', state.records.dateTo);
            if (state.records.search) params.set('search', state.records.search);
            var data = await smsRecordPage(params, state.records, pending);
            if (!pending.isConnected) return;
            state.records.total = data.total;
            state.records.totalPages = data.total_pages;

            var rows = data.records.length === 0
                ? '<tr><td colspan="9" class="text-center text-secondary" style="padding:32px;">No hay registros</td></tr>'
                : data.records.map(function(r) {
                    var apiInfo = '';
                    if (r.msgid) apiInfo += '<span class="text-secondary" style="font-size:11px;">ID: ' + escapeHtml(r.msgid) + '</span>';
                    if (r.api_msg) apiInfo += '<br><span class="text-secondary" style="font-size:11px;">' + escapeHtml(r.api_msg) + '</span>';
                    var senderName = escapeHtml(r.sender_full_name || r.sender_username || '-');
                    var senderBadge = r.sender_role === 'admin'
                        ? '<span style="display:inline-block;background:#EFF6FF;color:#1D4ED8;font-size:11px;padding:2px 8px;border-radius:999px;">' + senderName + '</span>'
                        : senderName;
                    return '<tr><td class="text-sm text-secondary">' + formatDate(r.created_at) + '</td><td class="text-sm" style="white-space:nowrap;">' + senderBadge + '</td><td>' + escapeHtml(r.phone) + '</td><td>' + escapeHtml(r.contact_name || '-') + '</td><td class="text-sm" style="max-width:250px;"><div style="display:flex;align-items:center;gap:6px;"><span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="' + escapeHtml(r.content) + '">' + escapeHtml(r.content) + '</span>' + smsCopyButton(r.content) + '</div></td><td>' + getStatusBadge(r.status) + '</td><td style="text-align:center;white-space:nowrap;">' + smsSegmentsCell(r) + '</td><td style="text-align:center;white-space:nowrap;">' + smsCharCountCell(r) + '</td><td class="text-sm">' + (apiInfo || '<span class="text-secondary">-</span>') + '</td></tr>';
                }).join('');

            container.innerHTML =
                '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Mis Registros SMS</h1>' +
                '<div class="card"><div class="card-body" style="padding-bottom:0;"><div class="toolbar"><div style="display:flex;gap:8px;flex:1;"><input type="text" class="search-input" placeholder="Buscar por numero, nombre, usuario o contenido..." value="' + escapeHtml(state.records.search) + '" onkeyup="handleRecordSearch(event)" style="flex:1;"><button onclick="triggerRecordSearch()" style="padding:8px 16px;background:#2563EB;color:#fff;border:none;border-radius:8px;cursor:pointer;font-size:14px;">Buscar</button></div><select onchange="handleRecordStatusFilter(this.value)"><option value="">Todos los estados</option><option value="delivered"' + (state.records.status==='delivered'?' selected':'') + '>Entregado</option><option value="sent"' + (state.records.status==='sent'?' selected':'') + '>Aceptado</option><option value="failed"' + (state.records.status==='failed'?' selected':'') + '>Fallido</option><option value="pending"' + (state.records.status==='pending'?' selected':'') + '>Pendiente</option><option value="verifying"' + (state.records.status==='verifying'?' selected':'') + '>En verificacion</option><option value="scheduled"' + (state.records.status==='scheduled'?' selected':'') + '>Programado</option></select><input type="date" lang="es" value="' + state.records.dateFrom + '" onchange="handleRecordDateFrom(this.value)" title="Fecha desde"><input type="date" lang="es" value="' + state.records.dateTo + '" onchange="handleRecordDateTo(this.value)" title="Fecha hasta"><button class="btn btn-primary btn-sm" onclick="setRecordsToday()">Hoy</button><button class="btn btn-secondary btn-sm" onclick="clearRecordsFilters()">Limpiar</button>' + (data.can_export ? recordsExportButton('sms', params) : '') + '</div></div><div class="table-container"><table><thead><tr><th>Fecha</th><th>Usuario</th><th>Telefono</th><th>Nombre</th><th>Contenido</th><th>Estado</th><th title="Segmentos de facturacion (regla por idioma: 70 con acentos o CJK, 160 sin acentos)">Segm.</th><th title="Caracteres del contenido enviado">Carac.</th><th>Detalles API</th></tr></thead><tbody>' + rows + '</tbody></table></div>' + recordsPagination(data, 'records') + '</div>';
        } catch (err) { if (!pending.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    function handleRecordSearch(event) {
        if (event.key === 'Enter' || event.type === 'blur') {
            state.records.search = event.target.value;
            state.records.page = 1;
            renderRecords(document.getElementById('page-content'));
        }
    }

    function triggerRecordSearch() {
        var input = document.querySelector('.search-input');
        if (input) {
            state.records.search = input.value;
            state.records.page = 1;
            renderRecords(document.getElementById('page-content'));
        }
    }
    function handleRecordStatusFilter(status) { state.records.status = status; state.records.page = 1; renderRecords(document.getElementById('page-content')); }
    function handleRecordDateFrom(date) { changeReportDay(state.records, true, date); state.records.page = 1; renderRecords(document.getElementById('page-content')); }
    function handleRecordDateTo(date) { changeReportDay(state.records, false, date); state.records.page = 1; renderRecords(document.getElementById('page-content')); }
    function setRecordsToday() { state.records.dateFrom = todayLocalStr(); state.records.dateTo = todayLocalStr(); state.records.page = 1; renderRecords(document.getElementById('page-content')); }
    function clearRecordsFilters() { state.records.status = ''; state.records.dateFrom = ''; state.records.dateTo = ''; state.records.search = ''; state.records.page = 1; renderRecords(document.getElementById('page-content')); }

    async function renderContentSearch(container) {
        container.innerHTML = loadingHtml();
        const pending = container.firstElementChild;
        try {
            var filters = await loadRecordsFilters(state.contentSearch.team);
            if (!pending.isConnected) return;
            if (!validRecordsSelection(filters, state.contentSearch.team, state.contentSearch.sender)) {
                return renderAccessDenied(container);
            }
            var teamOpts = filters.teams || [];
            var senderOpts = filters.accounts || [];
            var params = new URLSearchParams({ page: state.contentSearch.page, per_page: state.contentSearch.perPage, scope: 'team' });
            if (state.contentSearch.keyword) params.set('search', state.contentSearch.keyword);
            if (state.contentSearch.dateFrom) params.set('date_from', state.contentSearch.dateFrom);
            if (state.contentSearch.dateTo) params.set('date_to', state.contentSearch.dateTo);
            if (state.contentSearch.team) params.set('team', state.contentSearch.team);
            if (state.contentSearch.sender) params.set('sender', state.contentSearch.sender);
            var data = await smsRecordPage(params, state.contentSearch, pending);
            if (!pending.isConnected) return;
            state.contentSearch.total = data.total;
            state.contentSearch.totalPages = data.total_pages;

            var rows = data.records.length === 0
                ? '<tr><td colspan="9" class="text-center text-secondary" style="padding:32px;">No se encontraron mensajes con ese contenido</td></tr>'
                : data.records.map(function(r) {
                    var highlightContent = state.contentSearch.keyword ? highlightText(r.content, state.contentSearch.keyword) : escapeHtml(r.content);
                    var senderName = escapeHtml(r.sender_full_name || r.sender_username || '-');
                    var senderBadge = r.sender_role === 'admin'
                        ? '<span style="display:inline-block;background:#EFF6FF;color:#1D4ED8;font-size:11px;padding:2px 8px;border-radius:999px;">' + senderName + '</span>'
                        : senderName;
                    return '<tr><td class="text-sm text-secondary">' + formatDate(r.created_at) + '</td><td class="text-sm" style="white-space:nowrap;">' + senderBadge + '</td><td>' + escapeHtml(r.phone) + '</td><td>' + escapeHtml(r.contact_name || '-') + '</td><td class="text-sm" style="max-width:300px;"><div style="display:flex;align-items:center;gap:6px;"><span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="' + escapeHtml(r.content) + '">' + highlightContent + '</span>' + smsCopyButton(r.content) + '</div></td><td>' + getStatusBadge(r.status) + '</td><td style="text-align:center;white-space:nowrap;">' + smsSegmentsCell(r) + '</td><td style="text-align:center;white-space:nowrap;">' + smsCharCountCell(r) + '</td><td class="text-sm">' + (r.api_msg ? '<span class="text-secondary" style="font-size:11px;">' + escapeHtml(r.api_msg) + '</span>' : '<span class="text-secondary">-</span>') + '</td></tr>';
                }).join('');

            container.innerHTML =
                '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Buscar por Contenido</h1>' +
                '<div class="card"><div class="card-body" style="padding-bottom:0;"><div class="toolbar">' +
                '<select onchange="handleContentTeam(this.value)"><option value="">Todos los equipos</option>' + teamOpts.map(function(t) { return '<option value="' + t.id + '"' + (String(state.contentSearch.team) === String(t.id) ? ' selected' : '') + '>' + escapeHtml(t.label) + '</option>'; }).join('') + '</select>' +
                '<select onchange="handleContentSender(this.value)"><option value="">Todas las cuentas</option>' + senderOpts.map(function(a) { return '<option value="' + a.id + '"' + (String(state.contentSearch.sender) === String(a.id) ? ' selected' : '') + '>' + escapeHtml(a.label) + '</option>'; }).join('') + '</select>' +
                '<input type="text" class="search-input" placeholder="Ingrese palabra clave del mensaje o nombre de usuario..." value="' + escapeHtml(state.contentSearch.keyword) + '" onkeyup="handleContentSearch(event)" style="flex:2;"><input type="date" lang="es" value="' + state.contentSearch.dateFrom + '" onchange="handleContentDateFrom(this.value)" title="Fecha desde"><input type="date" lang="es" value="' + state.contentSearch.dateTo + '" onchange="handleContentDateTo(this.value)" title="Fecha hasta"><button class="btn btn-primary btn-sm" onclick="setContentToday()">Hoy</button><button class="btn btn-secondary btn-sm" onclick="clearContentSearch()">Limpiar</button>' +
                (data.can_export ? recordsExportButton('sms', params) : '') + '</div></div><div class="table-container"><table><thead><tr><th>Fecha</th><th>Usuario</th><th>Telefono</th><th>Nombre</th><th>Contenido</th><th>Estado</th><th title="Segmentos de facturacion">Segm.</th><th title="Caracteres del contenido enviado">Carac.</th><th>Detalles</th></tr></thead><tbody>' + rows + '</tbody></table></div>' + recordsPagination(data, 'contentSearch') + '</div>';
        } catch (err) { if (!pending.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    function handleContentSearch(event) { if (event.key === 'Enter') { state.contentSearch.keyword = event.target.value; state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); } }
    function handleContentDateFrom(date) { changeReportDay(state.contentSearch, true, date); state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); }
    function handleContentDateTo(date) { changeReportDay(state.contentSearch, false, date); state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); }
    function handleContentTeam(team) { state.contentSearch.team = team; state.contentSearch.sender = ''; state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); }
    function handleContentSender(sender) { state.contentSearch.sender = sender; state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); }
    function clearContentSearch() { state.contentSearch = { keyword: '', dateFrom: '', dateTo: '', page: 1, perPage: 20, total: 0, totalPages: 0, team: '', sender: '' }; renderContentSearch(document.getElementById('page-content')); }
    function setContentToday() { state.contentSearch.dateFrom = todayLocalStr(); state.contentSearch.dateTo = todayLocalStr(); state.contentSearch.page = 1; renderContentSearch(document.getElementById('page-content')); }

    function highlightText(text, keyword) {
        if (!keyword) return escapeHtml(text);
        var escaped = escapeHtml(text);
        var regex = new RegExp('(' + keyword.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'gi');
        return escaped.replace(regex, '<mark style="background:#FEF08A;padding:1px 2px;border-radius:2px;">$1</mark>');
    }

    // ------------------------------------------------------------
    // Actividad (Consolidado): unified per-action detail feed
    // (one row per voice call, SMS and email, with team column)
    // ------------------------------------------------------------
    async function renderActivityFeed(container) {
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando actividad...</p></div>';
        const st = state.activity;
        const pending = container.firstElementChild;
        try {
            const filters = await loadRecordsFilters(st.team);
            if (!pending.isConnected) return;
            if (!validRecordsSelection(filters, st.team, st.account)) return renderAccessDenied(container);
            const params = new URLSearchParams();
            if (st.kind) params.set('kind', st.kind);
            if (st.dateFrom) params.set('date_from', st.dateFrom);
            if (st.dateTo) params.set('date_to', st.dateTo);
            if (st.team) params.set('team', st.team);
            if (st.account) params.set('account', st.account);
            if (st.search) params.set('search', st.search);
            params.set('page', String(st.page || 1));
            params.set('per_page', String(st.perPage || 25));
            const data = await api('/api/activity?' + params.toString());
            if (!pending.isConnected) return;
            const rows = data.rows || [];
            const kindLabel = { phone: 'Telefono', sms: 'SMS', email: 'Email' };

            const teamOpts = (filters.teams || []).map(t =>
                '<option value="' + escapeHtml(String(t.id)) + '"' + (String(st.team) === String(t.id) ? ' selected' : '') + '>' +
                escapeHtml(t.label || ('#' + t.id)) + '</option>').join('');
            const accOpts = (filters.accounts || []).map(a =>
                '<option value="' + escapeHtml(String(a.id)) + '"' + (String(st.account) === String(a.id) ? ' selected' : '') + '>' +
                escapeHtml(a.label || ('#' + a.id)) + '</option>').join('');

            const kindBadge = function (k) {
                const c = { phone: 'badge-voice', sms: 'badge-sms', email: 'badge-email' }[k] || 'badge-default';
                return '<span class="badge ' + c + '">' + (kindLabel[k] || k) + '</span>';
            };

            let body = rows.map(function (r) {
                let extra = '';
                if (r.kind === 'phone') {
                    const dur = Math.round((r.duration_sec || 0) / 60 * 10) / 10;
                    extra = '<div class="cell-sub muted"><span data-ui>' + (r.answered ? 'Contestada' : 'Sin conexión') + '</span>' +
                        (dur ? ' · ' + dur + ' min' : '') + (r.country ? ' · ' + escapeHtml(r.country) : '') + '</div>';
                } else if (r.kind === 'sms') {
                    extra = r.content ? '<div class="cell-sub muted">' + escapeHtml(r.content) + '</div>' : '';
                } else if (r.kind === 'email') {
                    const rep = (r.reply_count == null) ? '' :
                        (r.reply_count > 0 ? 'Con respuesta' : 'Sin respuesta');
                    extra = '<div class="cell-sub muted">' + escapeHtml(r.content || '') +
                        (rep ? ' · <span data-ui class="' + (r.reply_count > 0 ? 'text-success' : '') + '">' + rep + '</span>' : '') + '</div>';
                }
                return '<tr>' +
                    '<td>' + kindBadge(r.kind) + ' <span class="cell-sub">#' + escapeHtml(r.kind === 'phone' ? String(r.id).slice(-12) : String(r.id)) + '</span></td>' +
                    '<td><div class="cell-main">' + escapeHtml(r.account || '-') + '</div><div class="cell-sub muted">' + escapeHtml(r.team_name || '-') + '</div></td>' +
                    '<td><div class="cell-main">' + escapeHtml(r.target || '-') + '</div>' + (r.contact ? '<div class="cell-sub muted">' + escapeHtml(r.contact) + '</div>' : '') + '</td>' +
                    '<td>' + (r.at ? formatFullDate(String(r.at).replace(' ', 'T')) : '-') + '</td>' +
                    '<td><span class="badge badge-status">' + escapeHtml(r.status || '-') + '</span>' + extra + '</td>' +
                    '</tr>';
            }).join('');

            const empty = '<tr><td colspan="5" class="text-center muted">Sin registros para este filtro</td></tr>';
            params.delete('page');
            params.delete('per_page');
            const exportUrl = '/api/activity?export=1&' + params.toString();
            container.innerHTML =
                '<div class="page-head"><h2>Actividad (Consolidado)</h2>' +
                '<p class="muted">SMS, correos y llamadas de Infinity sincronizadas con cuenta y equipo identificados.</p></div>' +
                '<div class="card">' +
                '  <div class="filter-row filter-row-multi">' +
                '    <select class="form-control" onchange="state.activity.kind=this.value;state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">' +
                '      <option value="">Todos</option><option value="phone"' + (st.kind === 'phone' ? ' selected' : '') + '>Telefono</option>' +
                '      <option value="sms"' + (st.kind === 'sms' ? ' selected' : '') + '>SMS</option>' +
                '      <option value="email"' + (st.kind === 'email' ? ' selected' : '') + '>Correo</option></select>' +
                '    <input type="date" lang="es" class="form-control" value="' + (st.dateFrom || '') + '" onchange="changeReportDay(state.activity,true,this.value);state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">' +
                '    <span class="text-secondary filter-sep">a</span>' +
                '    <input type="date" lang="es" class="form-control" value="' + (st.dateTo || '') + '" onchange="changeReportDay(state.activity,false,this.value);state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">' +
                '    <select class="form-control" onchange="state.activity.team=this.value;state.activity.account=\'\';state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">' +
                '      <option value="">Todos los equipos</option>' + teamOpts + '</select>' +
                '    <select class="form-control" onchange="state.activity.account=this.value;state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">' +
                '      <option value="">Todas las cuentas</option>' + accOpts + '</select>' +
                '    <input type="text" class="form-control" placeholder="Buscar destino / contacto..." value="' + escapeHtml(st.search || '') +
                '" onkeydown="if(event.key===\'Enter\'){state.activity.search=this.value;state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))}">' +
                '    <button class="btn btn-secondary btn-sm" onclick="state.activity.dateFrom=todayLocalStr();state.activity.dateTo=todayLocalStr();state.activity.page=1;renderActivityFeed(document.getElementById(\'page-content\'))">Hoy</button>' +
                '    <button class="btn btn-ghost btn-sm" onclick="stResetActivity();renderActivityFeed(document.getElementById(\'page-content\'))">Limpiar</button>' +
                '    <a class="btn btn-primary btn-sm" href="' + escapeHtml(exportUrl) + '" onclick="event.preventDefault();downloadRecordsCsv(null,this.getAttribute(&quot;href&quot;))">Exportar CSV</a>' +
                '  </div>' +
                '  <div class="table-wrap"><table class="table"><thead><tr>' +
                '    <th>Tipo</th><th>Cuenta / Equipo</th><th>Destino</th><th>Fecha y hora</th><th>Resultado</th>' +
                '  </tr></thead><tbody>' + (rows.length ? body : empty) + '</tbody></table></div>' +
                recordsPagination(data, 'activity') +
                '</div>';

            // Badge utility colors
            if (!document.getElementById('activity-badge-css')) {
                const s = document.createElement('style');
                s.id = 'activity-badge-css';
                s.textContent = '.badge-sms{background:#eef4ff;color:#1a56db}.badge-phone,.badge-voice{background:#ecfdf5;color:#047857}.badge-email{background:#fef3c7;color:#b45309}.badge-status{background:#f1f5f9;color:#475569}.text-success{color:#15803d}';
                document.head.appendChild(s);
            }
        } catch (e) {
            if (!pending.isConnected) return;
            container.innerHTML = '<div class="alert alert-error">Error cargando actividad: ' + escapeHtml(e.message || e) + '</div>';
        }
    }

    function stResetActivity() {
        state.activity = { page: 1, perPage: 25, total: 0, kind: '', dateFrom: '', dateTo: '', team: '', account: '', search: '' };
    }

    return {
        renderRecords, renderContentSearch, renderActivityFeed,
        handlers: {
            clearContentSearch, clearRecordsFilters, handleContentDateFrom, handleContentDateTo,
            handleContentSearch, handleContentSender, handleContentTeam, handleRecordDateFrom,
            handleRecordDateTo, handleRecordSearch, handleRecordStatusFilter, renderActivityFeed,
            setContentToday, setRecordsToday, stResetActivity, triggerRecordSearch
        }
    };
}
