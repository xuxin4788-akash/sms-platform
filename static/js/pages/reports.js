import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';
import { escapeHtml, todayLocalStr, withToday } from '../core/format.js';

export function createPage({
        ROLE_BADGE, ROLE_LABELS, currentSettlement, formatCost, formatDuration, formatPrice,
        hideModal, loadingHtml, nextSettlement, showModal, showOwnExtension, showToast, timeAgo
}) {
    async function exportAllTeamsStats() {
        try {
            var qs = state.allTeams.appliedQuery || '';
            var response = await fetch('/api/admin/export-teams' + (qs ? '?' + qs : ''), { credentials: 'include' });
            if (!response.ok) {
                var data = await response.json().catch(function() { return {}; });
                throw new Error(data.error || 'Error al exportar');
            }
            var blob = await response.blob();
            var url = window.URL.createObjectURL(blob);
            var a = document.createElement('a');
            a.href = url;
            a.download = 'equipos_' + new Date().toISOString().slice(0,10) + '.xlsx';
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            window.URL.revokeObjectURL(url);
            showToast('Exportacion completada', 'success');
        } catch (err) {
            showToast(err.message, 'error');
        }
    }

    // ============================================================
    // User Usage Statistics (Admin)
    // ============================================================
    async function renderUserUsage(container) {
        if (!['admin', 'team_admin'].includes(state.user.role)) { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando estadisticas...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            var params = new URLSearchParams();
            var dateFrom = state.userUsage.dateFrom || '';
            var dateTo = state.userUsage.dateTo || '';
            params.set('date_from', dateFrom);
            params.set('date_to', dateTo);
            var results = await Promise.all([
                api('/api/admin/user-usage?' + params.toString()),
                api('/api/admin/team-daily-stats?' + params.toString())
            ]);
            if (!pendingView?.isConnected) return;
            var data = results[0];
            var dailyData = results[1];
            var s = data.summary;
            var overallRate = s.total_all > 0 ? (s.total_sent / s.total_all * 100).toFixed(1) : 0;

            // Team stats cards
            var teamTotal = dailyData.total || 0;
            var teamToday = dailyData.today || 0;
            var teamSent = dailyData.sent || 0;
            var teamRate = teamTotal > 0 ? (teamSent / teamTotal * 100).toFixed(1) : 0;

            // Team summary panel
            var teamSummaryHtml = '';
            if (data.team_summary && data.team_summary.length > 0) {
                var teamRows = data.team_summary.map(function(t) {
                    var rateClass = t.rate >= 90 ? 'badge-success' : t.rate >= 70 ? 'badge-warning' : 'badge-danger';
                    return '<tr><td><strong>' + escapeHtml(t.team_name) + '</strong><br><small class="text-secondary">' + escapeHtml(t.team_admin || '-') + '</small></td><td style="text-align:center;">' + t.member_count + '</td><td style="text-align:right;font-weight:600;">' + t.total + '</td><td style="text-align:right;color:var(--success);">' + t.sent + '</td><td style="text-align:right;color:var(--danger);">' + t.failed + '</td><td style="text-align:right;"><span class="badge ' + rateClass + '">' + t.rate + '%</span></td></tr>';
                }).join('');
                teamSummaryHtml = '<div class="card mb-4"><div class="card-header"><h3>Resumen por Equipo</h3></div><div class="table-container"><table><thead><tr><th>Equipo</th><th style="text-align:center;">Miembros</th><th style="text-align:right;">Total SMS</th><th style="text-align:right;">Enviados</th><th style="text-align:right;">Fallidos</th><th style="text-align:right;">Exito</th></tr></thead><tbody>' + teamRows + '</tbody></table></div></div>';
            }

            var rows = data.users.map(function(u) {
                var rateClass = u.success_rate >= 90 ? 'badge-success' : u.success_rate >= 70 ? 'badge-warning' : u.total > 0 ? 'badge-danger' : 'badge-secondary';
                var lastAct = u.last_activity ? timeAgo(u.last_activity) : 'Sin actividad';
                var teamCell = u.team_affiliation ? '<small class="text-secondary">' + escapeHtml(u.team_affiliation) + '</small>' : '<span class="text-secondary">-</span>';
                return '<tr><td><strong>' + escapeHtml(u.username) + '</strong><br><small class="text-secondary">' + escapeHtml(u.full_name || '-') + (u.archived ? ' · Archivado' : '') + '</small></td><td>' + teamCell + '</td><td><span class="badge ' + (ROLE_BADGE[u.role]||'badge-gray') + '">' + escapeHtml(ROLE_LABELS[u.role]||u.role) + '</span></td><td style="text-align:right;font-weight:600;">' + u.total + '</td><td style="text-align:right;color:var(--success);">' + u.sent + '</td><td style="text-align:right;color:var(--danger);">' + u.failed + '</td><td style="text-align:right;color:var(--warning);">' + u.pending + '</td><td style="text-align:right;"><span class="badge ' + rateClass + '">' + u.success_rate + '%</span></td><td><small class="text-secondary">' + lastAct + '</small></td></tr>';
            }).join('');

            // Build chart
            var chartLabels = dailyData.daily_stats.map(r => r.day);
            var chartValues = dailyData.daily_stats.map(r => r.total);

            container.innerHTML = '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Uso por Usuario</h1><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;"><input type="date" lang="es" id="usage-date-from" class="form-control" style="width:auto;padding:6px 10px;" value="' + dateFrom + '" onchange="handleUsageDateFrom(this.value)"><span class="text-secondary">a</span><input type="date" lang="es" id="usage-date-to" class="form-control" style="width:auto;padding:6px 10px;" value="' + dateTo + '" onchange="handleUsageDateTo(this.value)"><button class="btn btn-primary btn-sm" onclick="applyUsageFilter()">Filtrar</button><button class="btn btn-secondary btn-sm" onclick="setUsageToday()">Hoy</button><button class="btn btn-ghost btn-sm" onclick="clearUsageFilters()">Limpiar</button></div></div><div class="stats-grid" style="grid-template-columns:repeat(4,1fr);margin-bottom:20px;"><div class="stat-card"><div class="stat-value">' + s.total_users + '</div><div class="stat-label">Usuarios activos</div></div><div class="stat-card"><div class="stat-value">' + teamTotal + '</div><div class="stat-label">Total SMS</div></div><div class="stat-card"><div class="stat-value" style="color:var(--success);">' + teamToday + '</div><div class="stat-label">Hoy</div></div><div class="stat-card"><div class="stat-value">' + teamRate + '%</div><div class="stat-label">Tasa de exito</div></div></div>' + teamSummaryHtml + '<div class="card mb-4"><div class="card-header"><h3>Envios diarios</h3></div><div class="card-body" style="padding:16px;"><canvas id="dailyChart" height="100"></canvas></div></div><div class="card"><div class="table-container"><table><thead><tr><th>Usuario</th><th>Equipo</th><th>Rol</th><th style="text-align:right;">Total</th><th style="text-align:right;">Enviados</th><th style="text-align:right;">Fallidos</th><th style="text-align:right;">Pendientes</th><th style="text-align:right;">Exito</th><th>Ultima actividad</th></tr></thead><tbody>' + (rows || '<tr><td colspan="9" class="empty-state">Sin datos</td></tr>') + '</tbody></table></div></div>';

            // Draw chart
            if (chartLabels.length > 0) drawDailyChart(chartLabels, chartValues);
        } catch (err) { if (!pendingView?.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    function handleUsageDateFrom(v) { state.userUsage.dateFrom = v; }
    function handleUsageDateTo(v) { state.userUsage.dateTo = v; }
    function applyUsageFilter() { renderUserUsage(document.getElementById('page-content')); }
    function setUsageToday() {
        state.userUsage.dateFrom = todayLocalStr();
        state.userUsage.dateTo = todayLocalStr();
        renderUserUsage(document.getElementById('page-content'));
    }
    function clearUsageFilters() {
        state.userUsage.dateFrom = '';
        state.userUsage.dateTo = '';
        renderUserUsage(document.getElementById('page-content'));
    }

    async function renderMyAccount(container) {
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando estadisticas...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            var params = new URLSearchParams();
            var { dateFrom, dateTo } = state.myAccount;
            if (dateFrom) params.set('date_from', dateFrom);
            if (dateTo) params.set('date_to', dateTo);

            var data = await api('/api/admin/unified-stats?' + params.toString());
            if (!pendingView?.isConnected) return;
            var myAcct = data.my_account || {};

            function statCard(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }

            var filterHtml = '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">Mi Cuenta</h1><div class="filter-row"><input type="date" lang="es" id="account-date-from" onchange="state.myAccount.dateFrom=this.value" class="form-control" value="' + dateFrom + '"><span class="text-secondary filter-sep">a</span><input type="date" lang="es" id="account-date-to" onchange="state.myAccount.dateTo=this.value" class="form-control" value="' + dateTo + '"><button class="btn btn-primary btn-sm" onclick="renderMyAccount(document.getElementById(\'page-content\'))">Filtrar</button></div></div>';

            var myRate = myAcct.total > 0 ? (myAcct.sent / myAcct.total * 100).toFixed(1) : '0.0';
            var myBilled = myAcct.billed_segments != null ? myAcct.billed_segments : (myAcct.total || 0);
            var myCost = myAcct.total_cost != null ? Number(myAcct.total_cost) : (Number(myAcct.total || 0) * Number(data.unit_price || 0));
            var billingNote = Number(data.unit_price) > 0 ? ('Costo por SMS facturado: ' + formatPrice(data.unit_price)) : 'Costo por SMS no configurado';
            if (state.user.role === 'team_member') filterHtml += '<button class="btn btn-secondary mb-4" onclick="showOwnExtension()">' + smsText('Mi extensión','我的分机') + '</button>';
            var html = filterHtml + '<div class="card mb-4"><div class="card-header card-header-wrap"><span style="font-size:20px;"></span><h3 style="margin:0;">Resumen de Cuenta</h3><span class="badge badge-primary header-badge" translate="no">' + escapeHtml(state.user.username) + '</span></div><div class="card-body"><div class="stats-grid" style="grid-template-columns:repeat(auto-fit,minmax(140px,1fr));">' + statCard('Total SMS', myAcct.total || 0) + statCard('SMS Facturados', myBilled, '#0F766E') + statCard('Enviados', myAcct.sent || 0, 'var(--success)') + statCard('Fallidos', myAcct.failed || 0, 'var(--danger)') + statCard('Costo Total', formatCost(myCost), 'var(--primary)') + statCard('Tasa de Exito', myRate + '%') + '</div><table class="info-table"><tbody><tr><td class="info-label" data-ui>SMS Pendientes</td><td class="info-value">' + (myAcct.pending || 0) + '</td></tr><tr><td class="info-label" data-ui>Facturacion</td><td class="info-value" data-ui>' + billingNote + ' <span class="text-secondary">(se cobra por segmento: 70 con acentos o CJK, 160 sin acentos; exitoso o fallido)</span></td></tr></tbody></table></div></div>';

            if (window.MobileNative?.getFloatingPlugin?.()) {
                html += '<div class="card mb-4"><div class="card-header"><h3 style="margin:0;">Widget flotante</h3></div>' +
                    '<div class="card-body"><p class="text-secondary" style="margin-top:0;">Muestra un botón flotante sobre otras aplicaciones para abrir el envío rápido de SMS sin volver a la app.</p>' +
                    '<div class="callout callout-warning" style="background:#EFF6FF;border:1px solid #BFDBFE;border-radius:8px;padding:12px;margin-bottom:12px;color:#1E40AF;font-size:13px;line-height:1.5;">' +
                    '<strong>Permisos necesarios:</strong> al activar, Android abrirá los ajustes para permitir "Mostrar sobre otras apps". También recomendamos permitir la ejecución en segundo plano / desactivar la optimización de batería.' +
                    '</div>' +
                    '<button id="bubble-toggle-btn" class="btn btn-primary" onclick="toggleSystemBubble()">Activar widget flotante</button> ' +
                    '<button class="btn btn-secondary" onclick="ensureBubblePermissions()">Solicitar permisos</button> ' +
                    '<button class="btn btn-secondary" onclick="runBubbleDiagnostic()">Diagnóstico</button> ' +
                    '<button class="btn btn-secondary" onclick="MobileNative.openBatterySettings()">Ajustes de batería</button>' +
                    '</div></div>';
            }

            container.innerHTML = html;
            if (window.MobileNative?.getFloatingPlugin?.()) refreshBubbleToggle();
        } catch (err) { if (!pendingView?.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    async function renderMyTeam(container) {
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando estadisticas...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            var params = new URLSearchParams();
            var { dateFrom, dateTo, userId: filterUserId } = state.myTeam;
            if (dateFrom) params.set('date_from', dateFrom);
            if (dateTo) params.set('date_to', dateTo);
            if (filterUserId) params.set('user_id', filterUserId);

            var data = await api('/api/admin/unified-stats?' + params.toString());
            if (!pendingView?.isConnected) return;
            var myTeam = data.my_team || {};

            function statCard(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }

            var userOptions = (data.users || []).map(function(u) {
                return '<option value="' + u.id + '"' + (filterUserId == u.id ? ' selected' : '') + '>' + escapeHtml(u.username) + (u.full_name ? ' - ' + escapeHtml(u.full_name) : '') + '</option>';
            }).join('');
            var filterHtml = '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">Mi Equipo</h1><div class="filter-row filter-row-multi">' +
                '<input type="date" lang="es" id="stats-date-from" class="form-control" value="' + escapeHtml(dateFrom || '') + '" onchange="handleMyTeamDateFrom(this.value)">' +
                '<span class="text-secondary filter-sep">a</span>' +
                '<input type="date" lang="es" id="stats-date-to" class="form-control" value="' + escapeHtml(dateTo || '') + '" onchange="handleMyTeamDateTo(this.value)">' +
                '<select id="stats-user-filter" class="form-control" onchange="state.myTeam.userId=this.value;applyMyTeamFilter()"><option value="">Todos los usuarios</option>' + userOptions + '</select>' +
                '<button class="btn btn-primary btn-sm" onclick="applyMyTeamFilter()">Filtrar</button>' +
                '<button class="btn btn-secondary btn-sm" onclick="setMyTeamToday()">Hoy</button>' +
                '<button class="btn btn-ghost btn-sm" onclick="resetMyTeamFilters()">Limpiar</button>' +
                '</div></div>';

            var html = filterHtml;
            if (myTeam && myTeam.member_count !== undefined) {
                var teamRate = myTeam.total > 0 ? (myTeam.sent / myTeam.total * 100).toFixed(1) : '0.0';
                var sentLabel = (dateFrom || dateTo) ? 'Enviados (periodo)' : 'Enviados Hoy';

                // Horizontal compact metric strip (replaces the tall vertical info table).
                var miniStat = function(label, value, color) {
                    return '<div style="flex:1 1 130px;min-width:130px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:12px 14px;">' +
                        '<div style="font-size:20px;font-weight:700;color:' + (color || '#1E293B') + ';line-height:1.2;white-space:nowrap;">' + value + '</div>' +
                        '<div style="font-size:12px;color:#64748B;margin-top:4px;">' + label + '</div></div>';
                };
                var statStrip = '<div style="display:flex;flex-wrap:wrap;gap:12px;margin-top:18px;">' +
                    miniStat('SMS Enviados', myTeam.sent || 0, '#10B981') +
                    miniStat('SMS Fallidos', myTeam.failed || 0, '#EF4444') +
                    miniStat('SMS Pendientes', myTeam.pending || 0, '#F59E0B') +
                    miniStat('SMS Facturados', myTeam.billed_segments != null ? myTeam.billed_segments : (myTeam.total || 0), '#0F766E') +
                    miniStat('Llamadas', myTeam.calls || 0, '#2563EB') +
                    miniStat('Conectadas', myTeam.answered || 0, '#10B981') +
                    miniStat('Tiempo Llamada', myTeam.talk_time ? formatDuration(myTeam.talk_time) : '0s') +
                    miniStat('Ultima Actividad', myTeam.last_activity ? timeAgo(myTeam.last_activity) : 'Sin actividad') +
                    '</div>';
                var footItems = [
                    '<span>Facturacion por segmento: 70 con acentos o CJK, 160 sin acentos (exito o fallo)</span>',
                    '<span>Costo por SMS: se configura por pais en Configuracion API SMS</span>',
                    '<span><span>Tope SMS compartido por miembro</span> · ' + (myTeam.daily_limit > 0 ? myTeam.daily_limit + ' SMS/usuario' : 'Sin limite') + '</span>'
                ].join('');
                var statFoot = '<div style="margin-top:14px;padding-top:12px;border-top:1px dashed #E2E8F0;display:flex;flex-wrap:wrap;gap:6px 24px;font-size:12px;color:#64748B;">' + footItems + '</div>';

                var teamCostVal = myTeam.total_cost != null
                    ? Number(myTeam.total_cost)
                    : (Number(myTeam.total) || 0) * Number(data.unit_price || 0);
                html += '<div class="card mb-4"><div class="card-header card-header-wrap"><span style="font-size:20px;"></span><h3 style="margin:0;">Resumen del Equipo</h3><span class="badge badge-success header-badge">' + escapeHtml(myTeam.team_name || '-') + '</span></div><div class="card-body"><div class="stats-grid stats-grid-5">' + statCard('Miembros', myTeam.member_count || 0) + statCard('Total SMS', myTeam.total || 0) + statCard(sentLabel, myTeam.today || 0, 'var(--success)') + statCard('Costo Total', formatCost(teamCostVal), 'var(--primary)') + statCard('Tasa de Exito', teamRate + '%') + '</div>' + statStrip + statFoot + '</div></div>';

                // Per-account breakdown, ordered by total SMS (backend) then username.
                var members = myTeam.members || [];
                var roleLabels = { admin: 'Administrador', team_admin: 'Admin. de Equipo', team_member: 'Miembro' };
                var memberRows = members.length === 0
                    ? '<tr><td colspan="10" class="text-center text-secondary" style="padding:24px;">Sin cuentas</td></tr>'
                    : members.map(function(mem) {
                        var rate = Number(mem.rate) || 0;
                        var rateBadge = rate >= 90 ? 'badge-green' : (rate >= 70 ? 'badge-orange' : 'badge-red');
                        var nameCell = '<strong>' + escapeHtml(mem.full_name || mem.username) + '</strong>' + (mem.archived ? ' · Archivado' : '') +
                            (mem.full_name ? '<div style="font-size:12px;color:#64748B;margin-top:2px;">' + escapeHtml(mem.username) + '</div>' : '');
                        return '<tr>' +
                            '<td>' + nameCell + '</td>' +
                            '<td><span class="badge badge-blue">' + (roleLabels[mem.role] || mem.role) + '</span></td>' +
                            '<td style="text-align:right;font-weight:600;">' + (mem.total || 0) + '</td>' +
                            '<td style="text-align:right;font-weight:600;color:#0F766E;" title="SMS facturados por segmento">' + (mem.billed_segments != null ? mem.billed_segments : (mem.total || 0)) + '</td>' +
                            '<td style="text-align:right;color:var(--success);">' + (mem.sent || 0) + '</td>' +
                            '<td style="text-align:right;color:var(--danger);">' + (mem.failed || 0) + '</td>' +
                            '<td style="text-align:right;color:var(--primary);font-weight:600;" title="Precio por SMS facturado (por pais)">' + formatPrice(Number(mem.unit_price) || 0) + '</td>' +
                            '<td style="text-align:right;color:var(--primary);font-weight:600;">' + formatCost(Number(mem.cost) || 0) + '</td>' +
                            '<td style="text-align:right;"><span class="badge ' + rateBadge + '">' + rate + '%</span></td>' +
                            '<td data-ui class="text-secondary text-sm">' + (mem.last_activity ? timeAgo(mem.last_activity) : 'Sin actividad') + '</td>' +
                            '</tr>';
                    }).join('');
                // Phone (Infinity) per-account rows: dialed, connected, duration.
                var phoneRows = members.length === 0
                    ? '<tr><td colspan="8" class="text-center text-secondary" style="padding:24px;">Sin cuentas</td></tr>'
                    : members.map(function(mem) {
                        var pcalls = Number(mem.calls) || 0;
                        var panswered = Number(mem.answered) || 0;
                        var ptime = Number(mem.talk_time) || 0;
                        var prate = pcalls > 0 ? (panswered / pcalls * 100).toFixed(1) : '0.0';
                        var prateBadge = prate >= 80 ? 'badge-green' : (prate >= 50 ? 'badge-orange' : 'badge-red');
                        var nameCell = '<strong>' + escapeHtml(mem.full_name || mem.username) + '</strong>' + (mem.archived ? ' · Archivado' : '') +
                            (mem.full_name ? '<div style="font-size:12px;color:#64748B;margin-top:2px;">' + escapeHtml(mem.username) + '</div>' : '');
                        return '<tr>' +
                            '<td>' + nameCell + '</td>' +
                            '<td><span class="badge badge-blue">' + (roleLabels[mem.role] || mem.role) + '</span></td>' +
                            '<td style="text-align:right;">' + pcalls + '</td>' +
                            '<td style="text-align:right;color:var(--success);">' + panswered + '</td>' +
                            '<td style="text-align:right;color:#2563EB;font-weight:600;">' + (ptime ? formatDuration(ptime) : '0s') + '</td>' +
                            '<td style="text-align:right;"><span class="badge ' + prateBadge + '">' + prate + '%</span></td>' +
                            '<td style="text-align:right;"><span class="badge badge-primary">' + (mem.extnumber || '—') + '</span></td>' +
                            '<td style="text-align:right;">' + (mem.calls ? mem.answered + '/' + mem.calls : '—') + '</td>' +
                            '</tr>';
                    }).join();
                if (typeof state.myTeam.tab !== 'string') state.myTeam.tab = 'sms';
                var smsTabBtn = state.myTeam.tab === 'sms' ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm';
                var phTabBtn = state.myTeam.tab === 'phone' ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm';
                html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Datos por Cuenta</h3><span class="badge badge-blue header-badge">' + members.length + ' cuentas</span>' +
                    '<div style="margin-left:auto;display:flex;gap:8px;">' +
                        '<button class="' + smsTabBtn + '" onclick="setMyTeamTab(1)">SMS</button>' +
                        '<button class="' + phTabBtn + '" onclick="setMyTeamTab(2)">Voz Infinity</button>' +
                    '</div></div>' +
                    (state.myTeam.tab === 'phone'
                        ? '<div class="table-container"><table><thead><tr><th>Cuenta</th><th>Rol</th><th style="text-align:right;">Llamadas</th><th style="text-align:right;">Conectadas</th><th style="text-align:right;">Tiempo</th><th style="text-align:right;">Exito</th><th style="text-align:right;">Extension</th><th style="text-align:right;">Conect/Llam</th></tr></thead><tbody>' + phoneRows + '</tbody></table></div>'
                        : '<div class="table-container"><table><thead><tr><th>Cuenta</th><th>Rol</th><th style="text-align:right;">Total SMS</th><th style="text-align:right;" title="SMS facturados por segmento">SMS Fact.</th><th style="text-align:right;">Enviados</th><th style="text-align:right;">Fallidos</th><th style="text-align:right;" title="Precio por SMS facturado (por pais)">Precio</th><th style="text-align:right;">Costo</th><th style="text-align:right;">Exito</th><th>Ultima Actividad</th></tr></thead><tbody>' + memberRows + '</tbody></table></div>') +
                    '</div>';
            } else {
                html += '<div class="card mb-4"><div class="card-body"><div class="empty-state"><h3>Sin datos de equipo</h3><p>No tienes acceso a datos de equipo.</p></div></div></div>';
            }

            container.innerHTML = html;
        } catch (err) { if (!pendingView?.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    function setMyTeamToday() {
        state.myTeam.dateFrom = todayLocalStr();
        state.myTeam.dateTo = todayLocalStr();
        renderMyTeam(document.getElementById('page-content'));
    }

    function handleMyTeamDateFrom(v) { state.myTeam.dateFrom = v; }
    function handleMyTeamDateTo(v) { state.myTeam.dateTo = v; }
    function applyMyTeamFilter() { renderMyTeam(document.getElementById('page-content')); }

    function resetMyTeamFilters() {
        state.myTeam.dateFrom = '';
        state.myTeam.dateTo = '';
        state.myTeam.userId = '';
        renderMyTeam(document.getElementById('page-content'));
    }

    function setMyTeamTab(tab) {
        state.myTeam.tab = tab === 2 ? 'phone' : 'sms';
        renderMyTeam(document.getElementById('page-content'));
    }

    async function renderAllTeams(container) {
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando estadisticas...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            var params = new URLSearchParams();
            var dateFrom = state.allTeams.dateFrom || '';
            var dateTo = state.allTeams.dateTo || '';
            if (dateFrom) params.set('date_from', dateFrom);
            if (dateTo) params.set('date_to', dateTo);

            var data = await api('/api/admin/unified-stats?' + params.toString());
            if (!pendingView?.isConnected) return;
            state.allTeams.appliedQuery = params.toString();
            var allTeamsList = data.all_teams_list || [];

            function statCard(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }

            var filterHtml = '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">Todos los Equipos</h1><div class="filter-row filter-row-multi"><input type="date" lang="es" id="stats-date-from" class="form-control" value="' + dateFrom + '" onchange="handleAllTeamsDateFrom(this.value)"><span class="text-secondary filter-sep">a</span><input type="date" lang="es" id="stats-date-to" class="form-control" value="' + dateTo + '" onchange="handleAllTeamsDateTo(this.value)"><button class="btn btn-primary btn-sm" onclick="applyAllTeamsFilter()">Filtrar</button><button class="btn btn-secondary btn-sm" onclick="setAllTeamsToday()">Hoy</button><button class="btn btn-ghost btn-sm" onclick="clearAllTeamsFilters()">Limpiar</button><button class="btn btn-secondary btn-sm" onclick="exportAllTeamsStats()">Exportar</button></div></div>';

            var html = filterHtml;
            if (allTeamsList && allTeamsList.length > 0) {
                var teamRows = allTeamsList.map(function(t) {
                    var r = t.total > 0 ? (t.sent / t.total * 100).toFixed(1) : '0.0';
                    var rateClass = r >= 90 ? 'badge-success' : r >= 70 ? 'badge-warning' : 'badge-danger';
                    var displayName = t.unit_role === 'admin' ? ('Administrador' + (state.user && state.user.username ? ' (' + state.user.username + ')' : '')) : (t.team_name || t.team_admin_username || 'Equipo');
                    var subName = t.unit_role === 'admin' ? 'Cuenta propia' : (t.unit_role === 'unassigned' ? 'SMS sin cuenta asignada (importacion)' : (t.team_admin_username || '-'));
                    var nameCell = '<strong>' + escapeHtml(displayName) + '</strong><br><small class="text-secondary">' + escapeHtml(subName) + '</small>';
                    var costVal = t.total_cost != null
                        ? Number(t.total_cost)
                        : (Number(t.total) || 0) * Number(data.unit_price || 0);
                    return '<tr><td' + (['admin','unassigned'].includes(t.unit_role) ? ' data-ui' : '') + '>' + nameCell + '</td><td style="text-align:center;">' + t.member_count + '</td><td style="text-align:right;font-weight:600;">' + t.total + '</td><td style="text-align:right;font-weight:600;color:#0F766E;" title="SMS facturados por segmento (70 con acentos o CJK, 160 sin acentos)">' + (t.billed_segments != null ? t.billed_segments : t.total) + '</td><td style="text-align:right;color:var(--success);">' + t.sent + '</td><td style="text-align:right;color:var(--danger);">' + t.failed + '</td><td style="text-align:right;" title="Precio medio por SMS facturado (por pais)">' + formatPrice(Number(t.unit_price) || 0) + '</td><td style="text-align:right;color:var(--primary);font-weight:600;">' + formatCost(costVal) + '</td><td style="text-align:right;font-weight:600;" title="Correos realmente enviados (excluye simulados, pendientes, fallidos)">' + (t.email_sent || 0) + '</td><td style="text-align:right;color:var(--primary);" title="Suma de las tarifas aplicadas al enviar">' + formatCost(Number(t.email_cost) || 0) + '</td><td style="text-align:right;color:var(--primary);">' + (t.today || 0) + '</td><td style="text-align:right;"><span class="badge ' + rateClass + '">' + r + '%</span></td></tr>';
                }).join('');
                var visibleTeams = allTeamsList.filter(function(t){ return t.unit_role !== 'unassigned'; }).length;
                html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Equipos</h3><span class="badge header-badge" style="background:var(--primary);color:#fff;">' + visibleTeams + ' equipos</span></div><div class="card-body"><div class="table-container"><table><thead><tr><th>Equipo</th><th style="text-align:center;">Miembros</th><th style="text-align:right;">Total SMS</th><th style="text-align:right;" title="SMS facturados por segmento (70 con acentos o CJK, 160 sin acentos)">SMS Fact.</th><th style="text-align:right;">Enviados</th><th style="text-align:right;">Fallidos</th><th style="text-align:right;" title="Precio medio por SMS facturado (por pais)">Precio</th><th style="text-align:right;">Costo</th><th style="text-align:right;" title="Correos realmente enviados (excluye simulados, pendientes, fallidos)">Correos</th><th style="text-align:right;" title="Costo de correos (precio global x enviados)">Costo Correo</th><th style="text-align:right;">Hoy</th><th style="text-align:right;">Exito</th></tr></thead><tbody>' + teamRows + '</tbody></table></div></div></div>';
            } else {
                html += '<div class="card mb-4"><div class="card-body"><div class="empty-state"><h3>Sin datos</h3><p>No hay datos de equipos disponibles.</p></div></div></div>';
            }

            container.innerHTML = html;
        } catch (err) { if (!pendingView?.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
    }

    function handleAllTeamsDateFrom(v) { state.allTeams.dateFrom = v; }
    function handleAllTeamsDateTo(v) { state.allTeams.dateTo = v; }
    function applyAllTeamsFilter() { renderAllTeams(document.getElementById('page-content')); }
    function setAllTeamsToday() {
        state.allTeams.dateFrom = todayLocalStr();
        state.allTeams.dateTo = todayLocalStr();
        renderAllTeams(document.getElementById('page-content'));
    }
    function clearAllTeamsFilters() {
        state.allTeams.dateFrom = '';
        state.allTeams.dateTo = '';
        renderAllTeams(document.getElementById('page-content'));
    }

    // ------------------------------------------------------------
    // Liquidacion (Settlement): cross-channel billing by team & account
    // ------------------------------------------------------------
    // Compare the same archive cutoff and owner breakdown across all admin reports.
    async function compareVoiceReports(route, from, to) {
        const params = new URLSearchParams({country:route.country,date_from:from,date_to:to,per_page:'500'});
        const counts = () => new Map();
        function add(map, key, n, answered, seconds, rated=0) {
            const sum = map.get(key) || [0,0,0,0];
            map.set(key,[sum[0]+n,sum[1]+answered,sum[2]+seconds,sum[3]+rated]);
        }
        function same(a,b) {
            return a.size===b.size && [...a].every(([key,value]) =>
                b.has(key) && value.every((n,i) => n===b.get(key)[i]));
        }
        const key = r => JSON.stringify([r.extension,r.binding,r.team_id,r.team,r.account_id,r.account]);
        const teamKey = (binding,id,name) => JSON.stringify([binding,id,name]);
        const expected = counts(), teams = counts(), records = counts();
        const staff = counts(), expectedStaff = counts();
        const staffKey = (id,name,uid) => JSON.stringify([id,name,uid]);
        let total = 0;
        for (const g of route.groups) {
            add(expected,teamKey(g.state,g.owner_id,g.owner_name),g.calls,g.connected,g.seconds,g.rated_seconds ?? 0);
            for (const e of g.staff || [])
                add(expectedStaff,staffKey(g.owner_id,g.owner_name,e.account_id),e.calls,e.connected,e.seconds,e.rated_seconds ?? 0);
            total += g.calls;
        }
        if (!total) throw new Error('Sin llamadas para comparar.');
        async function read(name) {
            const d = await api('/api/admin/voice/'+name+'?'+params.toString());
            if (d.report_source!=='archive' || d.country!==route.country || d.through_ve!==route.until || d.truncated)
                throw new Error('El corte cambió o está incompleto. Actualiza la liquidación.');
            return d;
        }
        for (let page=1; page<=Math.ceil(total/500); page++) {
            params.set('page',String(page));
            const d = await read('cdr');
            if (d.total!==total || d.page!==page || d.records.length!==Math.min(500,total-(page-1)*500))
                throw new Error('Revisa el total de llamadas y la paginación.');
            for (const r of d.records) {
                add(records,key(r),1,Number(!!r.respuesta),r.duracion_seg);
                const eligible = route.usd_per_minute && r.respuesta && r.duracion_seg > 0 &&
                    (!route.outbound_only || String(r.direccion).trim() === '2');
                const step = route.increment_seconds;
                const rated = eligible ? Math.ceil(r.duracion_seg / step) * step : 0;
                if (r.binding === 'matched')
                    add(staff,staffKey(r.team_id,r.team,r.account_id),1,Number(!!r.respuesta),r.duracion_seg,rated);
                add(teams,teamKey(r.binding,r.team_id,r.team),1,Number(!!r.respuesta),r.duracion_seg,rated);
            }
        }
        if (route.groups.every(g => Array.isArray(g.staff)) && !same(expectedStaff,staff))
            throw new Error('Diferencia por empleado en los registros de voz.');
        if (!same(expected,teams)) throw new Error('Diferencia entre los equipos y los registros.');
        if (route.usd_per_minute) {
            // Verify the displayed USD separately, using integer microdollars.
            const [whole,fraction=''] = route.usd_per_minute.split('.');
            const minute = BigInt(whole + fraction.padEnd(6,'0'));
            function checkAmount(row, seconds) {
                const micros = (minute * BigInt(seconds) + 30n) / 60n;
                const expectedUSD = String(micros / 1000000n)+'.'+String(micros % 1000000n).padStart(6,'0');
                if (row.rated_seconds !== seconds || row.estimate_usd !== expectedUSD)
                    throw new Error('Diferencia en segundos facturables o importe USD.');
            }
            for (const g of route.groups) {
                checkAmount(g,teams.get(teamKey(g.state,g.owner_id,g.owner_name))[3]);
                for (const e of g.staff || [])
                    checkAmount(e,staff.get(staffKey(g.owner_id,g.owner_name,e.account_id))[3]);
            }
            checkAmount(route,[...teams.values()].reduce((sum,row) => sum+row[3],0));
        }
        params.delete('page');
        for (const name of ['extension-stats','extension-summary']) {
            const d = await read(name), summary = counts();
            d.rows.forEach(r => add(summary,key(r),r.total,r.contestadas,r.duracion_total_seg));
            if (!same(records,summary)) throw new Error('Diferencia por extensión o cuenta en '+name);
        }
        return 'Los tres informes coinciden · '+total+' llamadas';
    }

    function combinedPreviewHtml(combined) {
        if (!combined) return '';
        const line = r => '<tr><td data-ui>'+escapeHtml(r.label)+'</td><td>'+r.sms_cost+'</td><td>'+r.mail_cost+
            '</td><td>'+r.legacy_cost+'</td><td>'+r.infinity+'</td><td><strong>'+r.combined+'</strong></td></tr>';
        return '<h4>Simulación consolidada · USD</h4>'+
            '<p class="text-secondary">Infinity sustituye la voz local (USD '+combined.excluded_local_voice+
            '). Se conserva la telefonía anterior. La voz sin equipo solo se suma a la plataforma. Los importes oficiales no cambian.</p>'+
            '<div class="table-container mb-4"><table><thead><tr><th>Equipo</th><th>SMS</th><th>Correo</th>'+
            '<th>Telefonía anterior</th><th>Infinity</th><th>Total estimado</th></tr></thead><tbody>'+
            combined.rows.map(line).join('')+'</tbody><tfoot>'+line(combined.total)+'</tfoot></table></div>'+
            (Number(combined.rounding_delta) ? '<p>Ajuste por redondeo de la plataforma · USD '+combined.rounding_delta+'</p>' : '');
    }

    function employeeVoiceHtml(group) {
        if (!group.staff?.length) return '';
        const rows = group.staff.map(e => '<tr><td>'+escapeHtml(e.names.join(' / '))+' (#'+e.account_id+')</td>'+
            '<td>'+escapeHtml(e.extensions.join(', ') || '—')+'</td><td>'+e.calls+'</td><td>'+e.connected+
            '</td><td>'+e.seconds+'</td><td>'+e.connected_seconds+'</td><td>'+(e.rated_seconds ?? '—')+
            '</td><td>'+(e.estimate_usd ?? '—')+'</td></tr>').join('');
        return '<details class="mb-4"><summary style="cursor:pointer;color:var(--primary)">Detalle por empleado · '+
            escapeHtml(group.owner_name)+' (#'+group.owner_id+') · '+group.employees+'</summary>'+
            '<div class="table-container"><table><thead><tr><th>Cuenta al llamar</th><th>Extensiones</th>'+
            '<th>Llamadas</th><th>Conectadas</th><th>Segundos</th><th>Seg. conectados</th>'+
            '<th>Seg. facturables</th><th>USD estimados</th></tr></thead><tbody>'+rows+'</tbody></table></div></details>';
    }

    function voicePreviewHtml(preview) {
        if (!preview?.total) return '';
        const row = (label,r) => '<tr><td data-ui>'+escapeHtml(label)+'</td><td>'+r.calls+'</td><td>'+r.connected+
            '</td><td>'+r.seconds+'</td><td>'+r.rated_seconds+'</td><td>'+r.estimate_usd+'</td></tr>';
        return '<h4>Consumo de voz · Países con tarifa</h4>' +
            (preview.incomplete.length ? '<p class="alert alert-warning">Cobertura parcial o sin datos · '+
                escapeHtml(preview.incomplete.join(', ').toUpperCase())+'</p>' : '') +
            (preview.total.excluded ? '<p>Conectadas sin tarifa por dirección · '+preview.total.excluded+'</p>' : '') +
            combinedPreviewHtml(preview.combined) + '<h4>Resumen de voz por equipo</h4>' +
            '<div class="table-container mb-4"><table><thead><tr><th>Equipo</th><th>Llamadas</th><th>Conectadas</th>'+
            '<th>Segundos</th><th>Seg. facturables</th><th>USD estimados</th></tr></thead><tbody>'+
            preview.teams.map(t => row(t.names.join(' / ')+' (#'+t.owner_id+')',t)).join('')+
            (preview.pending ? row('Sin equipo confirmado',preview.pending) : '')+
            '</tbody><tfoot>'+row('Total simulado',preview.total)+'</tfoot></table></div>';
    }

    function infinityBasisHtml(routes, from, to, preview) {
        if (!routes?.length) return '';
        const labels = {unknown:'Sin historial', unassigned:'Sin asignar', conflict:'Revisar vínculo'};
        const headers = ['Equipo al llamar','Empleados','Llamadas','Conectadas','Sin conexión','Segundos','Seg. conectados','Conectadas de 0 s','Seg. facturables','USD estimados'];
        const values = g => [g.calls,g.connected,g.calls-g.connected,g.seconds,g.connected_seconds,g.zero_seconds];
        const cells = list => list.map(v => '<td>'+v+'</td>').join('');
        return '<div class="card mb-4"><div class="card-header"><h3>Infinity · Consumo por equipo</h3></div>' +
            '<div class="card-body"><p class="text-secondary">Simulación en USD · Fuera de la liquidación. Solo llamadas conectadas con segundos positivos. Cada total se calcula antes de redondear. Hora de Venezuela.</p>' +
            voicePreviewHtml(preview) + routes.map((route,index) => {
                const cc = escapeHtml(route.country.toUpperCase());
                const tariff = route.usd_per_minute ? ' · USD ' + escapeHtml(route.usd_per_minute) + '/min · ' +
                    (route.increment_seconds === 60 ? 'minuto iniciado por llamada' : 'por segundo') +
                    (route.outbound_only ? ' · solo salientes' : '') : ' · Tarifa pendiente';
                if (route.status === 'not_synced') return '<p class="alert alert-warning">'+cc+tariff+' · Sin sincronización confirmada</p>';
                const range = 'Archivo desde '+escapeHtml(route.first)+' hasta '+escapeHtml(route.until)+' (fin excluido)';
                if (route.status === 'outside') return '<p class="alert alert-warning">'+cc+tariff+' · Periodo fuera del archivo. <span>'+range+'</span></p>';
                const totals = Array(6).fill(0);
                const charge = g => cells([g.rated_seconds ?? '—', g.estimate_usd ?? '—']);
                let inbound = 0, review = 0;
                const rows = route.groups.map(g => {
                    inbound += g.inbound_excluded || 0;
                    review += g.direction_review || 0;
                    const nums = values(g);
                    nums.forEach((n,i) => totals[i] += n);
                    const team = g.state === 'matched' ? g.owner_name+' (#'+g.owner_id+')' : labels[g.state] || 'Revisar';
                    return '<tr><td data-ui>'+escapeHtml(team)+'</td><td>'+(g.employees || '—')+'</td>'+cells(nums)+charge(g)+'</tr>';
                }).join('');
                return '<h4>'+cc+tariff+' · '+(route.status === 'partial' ? 'Cobertura parcial' : 'Periodo cubierto')+'</h4>' +
                    '<p class="text-secondary">'+range+'</p>' +
                    (route.outbound_only ? '<p>Sin tarifa · Entrantes con duración '+inbound+' · Dirección por revisar '+review+'</p>' : '') +
                    (from && to && totals[0] && from+' 00:00:00'>=route.first ?
                        '<button class="btn btn-secondary btn-sm mb-2" data-voice-check="'+index+'">Comparar 3 informes</button> <span role="status"></span>' : '') +
                    '<div class="table-container mb-4"><table><thead><tr>'+
                    headers.map(h => '<th>'+h+'</th>').join('')+'</tr></thead><tbody>'+rows+
                    '<tr><td colspan="2"><strong>Total '+cc+'</strong></td>'+cells(totals)+charge(route)+'</tr></tbody></table></div>' + route.groups.map(employeeVoiceHtml).join('');
            }).join('')+'</div></div>';
    }

    // Keep one snapshot for filtering and export. Money is in micro-USD times 60
    // so per-second rates (including Colombia) round only after aggregation.
    function estimateUnits(usd) {
        const [whole, fraction=''] = String(usd).split('.');
        return BigInt(whole + fraction.padEnd(6,'0'));
    }
    function estimateText(units) {
        const micros = (units + 30n) / 60n;
        return String(micros / 1000000n)+'.'+String(micros % 1000000n).padStart(6,'0');
    }
    function settlementLines(data) {
        const teams = new Map(data.teams.map(t => [t.team_id,t.team_username]));
        const lines = new Map();
        function line(country,team,account,teamLabel,accountLabel) {
            const key = JSON.stringify([country,team,account]);
            if (!lines.has(key)) lines.set(key,{country,team,account,teamLabel,accountLabel,ext:new Set(),
                sms:0n,mail:0n,legacy:0n,local:0n,voice:0n,calls:0,connected:0,seconds:0,rated:0});
            return lines.get(key);
        }
        for (const a of data.accounts) {
            const t = teams.has(a.team_id) ? String(a.team_id) : 'outside';
            const r = line((a.country || '').trim().toUpperCase() || 'Sin país',t,String(a.user_id),
                teams.get(a.team_id) || 'Sin equipo de liquidación',a.username);
            r.sms = estimateUnits(a.sms_cost)*60n;
            r.mail = estimateUnits(a.mail_cost)*60n;
            r.legacy = estimateUnits(a.legacy_cost)*60n;
            r.local = estimateUnits(a.voice_cost ?? 0)*60n;
        }
        if (data.pool?.sms_total) line('Sin país','pool','pool','Sin asignar','Sin asignar').sms = estimateUnits(data.pool.sms_cost)*60n;
        let balanced = true;
        for (const route of data.infinity_basis) {
            if (!route.usd_per_minute) continue;
            const rate = estimateUnits(route.usd_per_minute);
            for (const g of route.groups) {
                const matched = g.state === 'matched';
                const items = matched ? g.staff : [g];
                let groupVoice = 0n;
                for (const e of items) {
                    const r = line(route.country.toUpperCase(),matched ? String(g.owner_id) : 'pool',
                        matched ? String(e.account_id) : 'pool',matched ? g.owner_name : 'Sin asignar',
                        matched ? e.names.join(' / ') : 'Sin asignar');
                    for (const ext of e.extensions || []) r.ext.add(ext);
                    r.calls += e.calls;
                    r.connected += e.connected;
                    r.seconds += e.seconds;
                    r.rated += e.rated_seconds;
                    const cost = rate*BigInt(e.rated_seconds);
                    r.voice += cost;
                    groupVoice += cost;
                    if (estimateText(cost) !== e.estimate_usd) balanced = false;
                }
                if (estimateText(groupVoice) !== g.estimate_usd ||
                    ['calls','connected','seconds','rated_seconds'].some(k => items.reduce((n,e)=>n+e[k],0)!==g[k])) balanced = false;
            }
        }
        const rows = [...lines.values()];
        const totals = sumSettlement(rows);
        const preview = data.infinity_preview;
        if (data.scope === 'team') {
            const posted = totals.sms + totals.mail + totals.legacy + totals.local;
            if (posted !== estimateUnits(data.summary.total_cost)*60n ||
                posted !== estimateUnits(data.teams[0].total_cost)*60n) balanced = false;
        }
        if (preview?.combined) {
            if (estimateText(totals.voice)!==preview.total.estimate_usd ||
                estimateText(totals.sms+totals.mail+totals.legacy+totals.voice)!==preview.combined.total.combined) balanced=false;
            for (const t of data.teams) {
                const part = sumSettlement(rows.filter(r=>r.team===String(t.team_id)));
                if (part.sms!==estimateUnits(t.sms_cost)*60n || part.mail!==estimateUnits(t.mail_cost)*60n ||
                    part.legacy!==estimateUnits(t.legacy_cost)*60n) balanced=false;
            }
            for (const t of [...preview.teams, ...(preview.pending ? [preview.pending] : [])]) {
                const part = sumSettlement(rows.filter(r=>r.team===String(t.owner_id ?? 'pool')));
                if (estimateText(part.voice)!==t.estimate_usd || part.calls!==t.calls || part.rated!==t.rated_seconds) balanced=false;
            }
        }
        return {rows,balanced};
    }
    function sumSettlement(rows) {
        const totals = {sms:0n,mail:0n,legacy:0n,local:0n,voice:0n,calls:0,connected:0,seconds:0,rated:0};
        for (const r of rows) for (const k of Object.keys(totals)) totals[k]+=r[k];
        return totals;
    }
    function estimateCsv(rows) {
        const quote = value => {
            const text = String(value);
            return '"' + (/^[\s\u0000-\u001f]*[=+@-]/.test(text) ? "'" : '') + text.replace(/"/g,'""') + '"';
        };
        return '\uFEFF'+rows.map(row=>row.map(quote).join(',')).join('\r\n');
    }
    function renderSettlementLines(el,data) {
        const teamOnly = data.scope === 'team';
        const {rows,balanced} = settlementLines(data);
        const preview = data.infinity_preview;
        const missing = (preview?.incomplete || []).join(', ').toUpperCase();
        const coverage = !preview?.total ? 'Sin datos de voz con tarifa' :
            (missing ? 'Cobertura parcial · '+missing : teamOnly ? 'Solo llamadas archivadas y asignadas al equipo' : 'Cobertura del periodo')+
            (preview.total.excluded ? ' · Sin tarifa por dirección '+preview.total.excluded : '');
        const headers = ['País','Equipo','Cuenta','Extensiones','Llamadas','Conectadas','Segundos','Seg. facturables','SMS','Correo','Telefonía anterior',
            ...(teamOnly ? ['Voz local','Total liquidado USD','Infinity','Total simulado USD'] : ['Infinity','Total USD'])];
        const label = (name,id) => /^\d+$/.test(id) ? name+' (#'+id+')' : name;
        const values = r => [r.calls,r.connected,r.seconds,r.rated,...[r.sms,r.mail,r.legacy].map(estimateText),
            ...(teamOnly ? [estimateText(r.local),estimateText(r.sms+r.mail+r.legacy+r.local)] : []),
            ...(preview?.total ? [estimateText(r.voice),estimateText(r.sms+r.mail+r.legacy+r.voice)] : ['—','—'])];
        el.innerHTML = '<div class="card-header"><h3>Detalle de la simulación · USD</h3></div><div class="card-body">'+
            '<p class="text-secondary">País de la cuenta para SMS, correo y telefonía anterior. Para Infinity se usa el país de la llamada y el equipo al llamar. Los filtros solo afectan este detalle.</p>'+
            '<p class="text-secondary">'+escapeHtml(coverage)+'</p>'+
            (preview?.total ? (balanced ? (teamOnly ? '<p>Importes conciliados · Mi equipo</p>' : '<p>Importes conciliados · Empleados, equipos y plataforma</p>') :
                '<p class="alert alert-warning">Diferencia en la simulación. Revisa los importes.</p>') : '')+
            '<div class="filter-row filter-row-multi mb-4"><select aria-label="País"></select><select aria-label="Equipo"></select><select aria-label="Cuenta"></select>'+
            '<button class="btn btn-secondary btn-sm">Limpiar filtros</button><button class="btn btn-primary btn-sm">Exportar CSV</button></div>'+
            '<div class="table-container" style="max-height:440px;overflow:auto"><table style="white-space:nowrap"><thead style="position:sticky;top:0;background:white"></thead><tbody></tbody><tfoot style="position:sticky;bottom:0;background:white"></tfoot></table></div></div>';
        const [country,team,employee] = el.querySelectorAll('select');
        for (const select of [country,team,employee]) {
            select.className='form-control';
            select.style.maxWidth='100%';
        }
        const [clear,download] = el.querySelectorAll('button');
        const exportAllowed = !teamOnly || data.can_export === true;
        if (!exportAllowed) download.remove();
        function options(select,title,list,key) {
            const entries = new Map(list.map(r=>[r[key],key==='country' ? r.country : label(r[key+'Label'],r[key])]));
            select.replaceChildren(new Option(title,''),...[...entries].sort((a,b)=>a[1].localeCompare(b[1])).map(([v,t])=>new Option(t,v)));
        }
        const tableRow = (cells,tag='td') => '<tr>'+cells.map((c,i)=>'<'+tag+(i<3?' data-ui':'')+'>'+escapeHtml(String(c))+'</'+tag+'>').join('')+'</tr>';
        el.querySelector('thead').innerHTML=tableRow(headers,'th');
        options(country,'Todos los países',rows,'country');
        function draw(resetTeam=false,resetEmployee=false) {
            let selected = rows.filter(r=>!country.value || r.country===country.value);
            if (resetTeam) options(team,'Todos los equipos',selected,'team');
            selected = selected.filter(r=>!team.value || r.team===team.value);
            if (resetEmployee) options(employee,'Todas las cuentas',selected,'account');
            selected = selected.filter(r=>!employee.value || r.account===employee.value);
            const body = selected.map(r=>[r.country,label(r.teamLabel,r.team),label(r.accountLabel,r.account),[...r.ext].join(' / '),...values(r)]);
            const total = ['Total filtrado','','','',...values(sumSettlement(selected))];
            el.querySelector('tbody').innerHTML=body.map(c=>tableRow(c)).join('');
            el.querySelector('tfoot').innerHTML=tableRow(total,'th');
            if (!exportAllowed) return;
            download.disabled=!balanced || !body.length;
            download.onclick=async ()=>{
                if (teamOnly) {
                    const current = download.onclick;
                    download.disabled = true;
                    try {
                        const check = await api('/api/team/settlement/export-check');
                        if (!download.isConnected || current !== download.onclick) return;
                        if (check.team_id !== data.teams[0].team_id) throw new Error('Acceso denegado');
                    } catch (err) {
                        showToast(err.message,'error');
                        return;
                    } finally {
                        if (current === download.onclick) download.disabled = false;
                    }
                }
                const matrix = [['Desde VE','Hasta VE','Simulación',...headers],
                    ...[...body,total].map(r=>[data.date_from,data.date_to,coverage,...r])];
                const url=URL.createObjectURL(new Blob([estimateCsv(matrix)],{type:'text/csv;charset=utf-8'}));
                const a=document.createElement('a');
                a.href=url;
                a.download='simulacion-'+(data.date_from || 'inicio')+'-'+(data.date_to || 'fin')+'.csv';
                a.click();
                setTimeout(()=>URL.revokeObjectURL(url),1000);
            };
        }
        country.onchange=()=>draw(true,true);
        team.onchange=()=>draw(false,true);
        employee.onchange=()=>draw();
        clear.onclick=()=>{country.value=''; draw(true,true);};
        draw(true,true);
    }


    async function renderSettlement(container) {
        const requestId = nextSettlement();
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando liquidacion...</p></div>';
        try {
            var params = new URLSearchParams();
            if (!state.settlement) state.settlement = withToday();
            if (state.settlement.dateFrom) params.set('date_from', state.settlement.dateFrom);
            if (state.settlement.dateTo) params.set('date_to', state.settlement.dateTo);
            const teamView = state.user.role==='team_admin';
            var data = await api((teamView ? '/api/team/settlement?' : '/api/admin/settlement?') + params.toString());
            if (teamView && (data.scope !== 'team' || data.teams?.length !== 1 ||
                data.teams[0].team_id !== state.user.id || data.pool || data.outside_teams ||
                data.accounts.some(r=>r.team_id !== state.user.id) ||
                data.infinity_basis.some(route=>route.groups.some(g=>g.state!=='matched' || g.owner_id!==state.user.id)))) throw new Error('Respuesta de equipo inválida');
            if (requestId !== currentSettlement() || !container.isConnected) return;
            var accounts = data.accounts || [];
            var teams = data.teams || [];
            var actions = data.actions || [];
            var summary = data.summary || {};

            function sCard(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }
            function durFmt(sec) {
                var s = Number(sec) || 0;
                return Math.floor(s / 60) + 'm ' + (s % 60) + 's';
            }

            var filterHtml = '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">'+(teamView ? 'Liquidación de mi equipo · Solo lectura' : 'Liquidacion por Cuenta y Equipo')+'</h1>' +
                '<div class="filter-row filter-row-multi"><input type="date" lang="es" class="form-control" value="' + (state.settlement.dateFrom || '') + '" onchange="state.settlement.dateFrom=this.value"><span class="text-secondary filter-sep">a</span>' +
                '<input type="date" lang="es" class="form-control" value="' + (state.settlement.dateTo || '') + '" onchange="state.settlement.dateTo=this.value">' +
                '<button class="btn btn-primary btn-sm" onclick="renderSettlement(document.getElementById(\'page-content\'))">Filtrar</button>' +
                '<button class="btn btn-secondary btn-sm" onclick="state.settlement.dateFrom=todayLocalStr();state.settlement.dateTo=todayLocalStr();renderSettlement(document.getElementById(\'page-content\'))">Hoy</button>' +
                '<button class="btn btn-ghost btn-sm" onclick="state.settlement.dateFrom=' + "''" + ';state.settlement.dateTo=' + "''" + ';renderSettlement(document.getElementById(\'page-content\'))">Limpiar</button></div></div>';

            var html = filterHtml;
            html += '<div class="stat-grid mb-4" style="display:flex;flex-wrap:wrap;gap:16px;">' +
                sCard(summary.member_count + ' cuentas', summary.member_count, '#0EA5E9') +
                sCard('Segmentos SMS', summary.sms_segments || 0, '#2563EB') +
                sCard('Costo SMS', formatCost(summary.sms_cost), '#2563EB') +
                sCard('Costo Voz', formatCost(summary.voice_cost), '#7C3AED') +
                sCard('Cargos historicos', formatCost(summary.legacy_cost), '#0891B2') +
                sCard('Costo Mail', formatCost(summary.mail_cost), '#D97706') +
                sCard('Total', formatCost(summary.total_cost), '#0F766E') +
                '</div>';

            const review = data.review;
            if (review) {
                const notes = [];
                if (review.mail_paused) notes.push('SMTP pausado');
                if (!review.mail_unit) notes.push('Tarifa actual de correo en cero');
                if (review.legacy_mail_sent) notes.push(review.legacy_mail_sent +
                    ' correos anteriores sin precio individual · Tarifa de referencia fija USD ' +
                    Number(review.legacy_mail_unit).toFixed(6));
                if (review.zero_price_segments) notes.push(review.zero_price_segments + ' segmentos de cuenta sin tarifa SMS');
                if (review.unowned_mail_sent || review.unowned_calls) notes.push('Fuera de la liquidación por falta de cuenta · ' +
                    review.unowned_mail_sent + ' correos enviados y ' + review.unowned_calls + ' llamadas conectadas');
                html += '<div class="alert ' + (review.balanced ? 'alert-success' : 'alert-error') + '">' +
                    (review.balanced ? 'Los importes por país, equipo y cuenta coinciden con el total de la plataforma.' :
                        'Hay diferencias en los importes. Revise el desglose antes de liquidar.') + '</div>';
                if (notes.length) html += '<div class="alert alert-warning">' + notes.join('<br>') + '</div>';
            }
            if (summary.unassigned_sms?.sms_total) {
                const u = summary.unassigned_sms;
                html += '<p class="text-secondary">Incluido en el total sin asignar a cuentas individuales · ' +
                    u.sms_total + ' intentos SMS · ' + u.sms_segments + ' segmentos · ' + formatCost(u.sms_cost) + '</p>';
            }
            if (!teamView) html += '<div class="card mb-4"><div class="card-header"><h3>Costos por país de la cuenta</h3></div>' +
                '<div class="table-container"><table><thead><tr><th>País</th><th>SMS</th><th>Voz</th><th>Cargos históricos</th><th>Correo</th><th>Total</th></tr></thead><tbody>' +
                (data.countries || []).map(r => '<tr><td data-ui>' + escapeHtml(r.country) + '</td>' +
                    ['sms_cost','voice_cost','legacy_cost','mail_cost','total_cost'].map(k=>'<td>'+formatCost(r[k])+'</td>').join('') +
                    '</tr>').join('') + '</tbody></table></div></div>';

            html += '<section class="card mb-4" data-estimate-lines></section>';
            if (teamView) {
                const combined = data.infinity_preview.combined;
                if (combined) html += '<div class="card mb-4"><div class="card-body"><h3>Simulación de mi equipo · USD '+
                    combined.total.combined+'</h3><p>Infinity sustituye la voz local. Solo se incluyen llamadas asignadas a este equipo al llamar. No modifica la liquidación.</p></div></div>';
            } else {
                html += infinityBasisHtml(data.infinity_basis, data.date_from, data.date_to, data.infinity_preview);
            }

            // ---- By team ----
            const teamNames = new Map(teams.map(t => [t.team_id, t.team_username]));
            const teamDisplay = [...teams];
            if (data.outside_teams) teamDisplay.push({...data.outside_teams, team_name:'Cuentas fuera de equipos'});
            if (data.pool?.sms_total) teamDisplay.push({...data.pool, team_name:'SMS sin asignar'});
            var teamRows = teamDisplay.map(function(t) {
                return '<tr><td' + (t.team_id == null ? ' data-ui' : '') + '><strong>' + escapeHtml(t.team_name || t.team_username) + '</strong><br><small class="text-secondary">' + escapeHtml(t.team_username || '-') + '</small></td>' +
                    '<td style="text-align:center;">' + t.member_count + '</td>' +
                    '<td style="text-align:right;">' + t.sms_total + '</td><td style="text-align:right;">' + t.sms_segments + '</td><td style="text-align:right;color:#2563EB;font-weight:600;" title="SMS facturados (segmentos) x precio del pais">' + formatCost(t.sms_cost) + '</td>' +
                    '<td style="text-align:right;">' + t.voice_completed + '</td><td style="text-align:right;color:#7C3AED;" title="Voz: duracion completada">' + durFmt(t.voice_duration) + '</td><td style="text-align:right;color:#7C3AED;">' + formatCost(t.voice_cost) + '</td>' +
                    '<td style="text-align:right;">' + formatCost(t.legacy_cost) + '</td>' +
                    '<td style="text-align:right;">' + t.mail_sent + '</td><td style="text-align:right;color:#D97706;">' + formatCost(t.mail_cost) + '</td>' +
                    '<td style="text-align:right;color:#0F766E;font-weight:700;">' + formatCost(t.total_cost) + '</td></tr>';
            }).join('');
            html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Resumen por Equipo</h3><span class="badge header-badge" style="background:var(--primary);color:#fff;">' + teams.length + ' equipos</span></div><div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>Equipo</th><th style="text-align:center;">Cuentas</th>' +
                '<th style="text-align:right;">Intentos SMS</th><th style="text-align:right;">Segmentos</th><th style="text-align:right;">Costo SMS</th>' +
                '<th style="text-align:right;">Conectadas</th><th style="text-align:right;">Duracion</th><th style="text-align:right;">Costo Voz</th>' +
                '<th style="text-align:right;">Cargos historicos</th>' +
                '<th style="text-align:right;">Correos enviados</th><th style="text-align:right;">Costo Mail</th>' +
                '<th style="text-align:right;">Total</th></tr></thead><tbody>' + (teamRows || '<tr><td colspan="12" style="text-align:center;">Sin datos</td></tr>') + '</tbody></table></div></div></div>';

            // ---- By account ----
            var acctRows = accounts.map(function(a) {
                return '<tr><td><strong>' + escapeHtml(a.full_name || a.username) + '</strong><br><small class="text-secondary">' + escapeHtml(a.username) + (a.archived ? ' · Archivado' : '') + (a.role ? ' · ' + escapeHtml(a.role) : '') + '</small></td>' +
                    '<td style="text-align:center;">' + (teamNames.get(a.team_id) ? escapeHtml(teamNames.get(a.team_id)) : '<span data-ui>Sin equipo</span>') + '</td><td>' + escapeHtml((a.country || '—').toUpperCase()) + '</td>' +
                    '<td style="text-align:right;">' + a.sms_total + '</td><td style="text-align:right;">' + a.sms_segments + '</td><td style="text-align:right;color:#2563EB;font-weight:600;">' + formatCost(a.sms_cost) + '</td>' +
                    '<td style="text-align:right;">' + a.voice_completed + '</td><td style="text-align:right;color:#7C3AED;">' + formatCost(a.voice_cost) + '</td>' +
                    '<td style="text-align:right;">' + formatCost(a.legacy_cost) + '</td>' +
                    '<td style="text-align:right;">' + a.mail_sent + '</td><td style="text-align:right;color:#D97706;">' + formatCost(a.mail_cost) + '</td>' +
                    '<td style="text-align:right;color:#0F766E;font-weight:700;">' + formatCost(a.total_cost) + '</td></tr>';
            }).join('');
            html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Resumen por Cuenta</h3><span class="badge header-badge" style="background:var(--secondary);color:#fff;">' + accounts.length + ' cuentas</span></div><div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>Cuenta</th><th style="text-align:center;">Equipo</th><th>País</th>' +
                '<th style="text-align:right;">Intentos SMS</th><th style="text-align:right;">Segmentos</th><th style="text-align:right;">Cost.</th>' +
                '<th style="text-align:right;">Conectadas</th><th style="text-align:right;">Cost.</th>' +
                '<th style="text-align:right;">Cargos historicos</th>' +
                '<th style="text-align:right;">Correos enviados</th><th style="text-align:right;">Cost.</th>' +
                '<th style="text-align:right;">Total</th></tr></thead><tbody>' + (acctRows || '<tr><td colspan="12" style="text-align:center;">Sin datos</td></tr>') + '</tbody></table></div></div></div>';

            if (teamView) {
                container.innerHTML = html;
                renderSettlementLines(container.querySelector('[data-estimate-lines]'),data);
                return;
            }
            // ---- Action stats by account ----
            var actionRows = actions.map(function(x) {
                return '<tr><td><strong>' + escapeHtml(x.full_name || x.username) + '</strong><br><small class="text-secondary">' + escapeHtml(x.username) + '</small></td>' +
                    '<td style="text-align:right;">' + x.sms_sends + '</td>' +
                    '<td style="text-align:right;">' + x.voice_calls + '</td>' +
                    '<td style="text-align:right;">' + x.email_sends + '</td>' +
                    '<td style="text-align:right;">' + x.groups_created + '</td>' +
                    '<td style="text-align:right;color:#0F766E;font-weight:600;">' + formatCost(x.total_cost) + '</td></tr>';
            }).join('');
            html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Acciones por Cuenta</h3></div><div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>Cuenta</th><th style="text-align:right;">SMS enviados</th><th style="text-align:right;">Llamadas</th><th style="text-align:right;">Correos</th><th style="text-align:right;">Grupos</th><th style="text-align:right;">Costo</th></tr></thead><tbody>' +
                (actionRows || '<tr><td colspan="6" style="text-align:center;">Sin datos</td></tr>') + '</tbody></table></div></div></div>';

            container.innerHTML = html;
            renderSettlementLines(container.querySelector('[data-estimate-lines]'),data);
            container.querySelectorAll('[data-voice-check]').forEach(button => {
                button.onclick = async () => {
                    const status = button.nextElementSibling;
                    button.disabled = true;
                    status.textContent = 'Comparando…';
                    try {
                        status.textContent = await compareVoiceReports(data.infinity_basis[button.dataset.voiceCheck],
                            data.date_from,data.date_to);
                    } catch (err) { status.textContent = err.message; }
                    finally { button.disabled = false; }
                };
            });
        } catch (err) {
            if (requestId === currentSettlement()) container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
        }
    }

    function pctFmt(v) {
        return (Number(v || 0) * 100).toFixed(0) + '%';
    }

    function riskBadge(risk) {
        if (risk === 'pending') return '<span class="badge badge-gray">Pendiente de sincronización</span>';
        if (risk === 'red') return '<span class="badge badge-red">Riesgo alto</span>';
        if (risk === 'yellow') return '<span class="badge badge-yellow">Atencion</span>';
        return '<span class="badge badge-green">OK</span>';
    }

    async function renderWorkQuality(container) {
        const admin=state.user.role==='admin';
        if (!admin && !(state.user.role==='team_admin' && state.user.permissions.includes('work-quality'))) {
            container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>';
            return;
        }
        container.innerHTML = '<div class="loading"><div class="spinner"></div><p>Cargando control de calidad...</p></div>';
        const pendingView = container.firstElementChild;
        try {
            if (!state.workQuality) state.workQuality = withToday({ staleDays: 7, team: '' });
            var params = new URLSearchParams();
            if (state.workQuality.dateFrom) params.set('date_from', state.workQuality.dateFrom);
            if (state.workQuality.dateTo) params.set('date_to', state.workQuality.dateTo);
            params.set('stale_days', state.workQuality.staleDays || 7);
            if (admin && state.workQuality.team) params.set('team', state.workQuality.team);
            var data = await api('/api/admin/work-quality?' + params.toString());
            if (!pendingView?.isConnected) return;
            var accounts = data.accounts || [];
            var teams = data.teams || [];
            var summary = data.summary || {};

            function sCard(label, value, color) {
                return '<div class="stat-card"><div class="stat-value" style="' + (color ? 'color:' + color : '') + '">' + value + '</div><div class="stat-label">' + label + '</div></div>';
            }

            var teamOpts = '<option value="">Todos los equipos</option>' + (data.team_choices || teams).map(function(t) {
                return '<option value="' + t.team_id + '"' + (String(state.workQuality.team) === String(t.team_id) ? ' selected' : '') + '>' + escapeHtml(t.team_name) + '</option>';
            }).join('');

            var filterHtml =
                '<div class="page-header page-filter mb-4"><h1 style="font-size:22px;font-weight:700;">Control de Calidad del Trabajo</h1>' +
                '<div class="filter-row filter-row-multi">' +
                (admin ? '<select onchange="state.workQuality.team=this.value;renderWorkQuality(document.getElementById(\'page-content\'))">' + teamOpts + '</select>'  : '') +
                '<input type="date" lang="es" class="form-control" value="' + (state.workQuality.dateFrom || '') + '" onchange="state.workQuality.dateFrom=this.value">' +
                '<span class="text-secondary filter-sep">a</span>' +
                '<input type="date" lang="es" class="form-control" value="' + (state.workQuality.dateTo || '') + '" onchange="state.workQuality.dateTo=this.value">' +
                '<button class="btn btn-primary btn-sm" onclick="renderWorkQuality(document.getElementById(\'page-content\'))">Filtrar</button>' +
                '<label class="text-secondary text-sm" style="display:flex;align-items:center;gap:6px;">Sin contacto ' +
                '<input type="number" min="1" max="60" style="width:60px;" value="' + (state.workQuality.staleDays || 7) + '" onchange="state.workQuality.staleDays=this.value;renderWorkQuality(document.getElementById(\'page-content\'))">' +
                ' dias</label>' +
                '<button class="btn btn-ghost btn-sm" onclick="state.workQuality.dateFrom=state.workQuality.dateTo=todayLocalStr();state.workQuality.team=\'\';state.workQuality.staleDays=7;renderWorkQuality(document.getElementById(\'page-content\'))">Limpiar</button>' +
                '</div></div>';

            var html = filterHtml;
            html += '<div class="text-secondary text-sm mb-4"><strong>Infinity (VE)</strong> ' +
                (data.coverage || []).map(function(line) {
                    return escapeHtml(line).replace('Sin cobertura','<span>Sin cobertura confirmada</span>');
                }).join(' · ') + '<p>Si faltan llamadas por sincronizar, las cuentas sin acciones quedan pendientes de revisión.</p></div>';
            html += '<div class="stat-grid mb-4" style="display:flex;flex-wrap:wrap;gap:16px;">' +
                sCard(summary.red + ' en riesgo', summary.red, '#DC2626') +
                sCard(summary.yellow + ' en atencion', summary.yellow, '#D97706') +
                sCard(summary.green + ' al dia', summary.green, '#059669') +
                sCard('Pendiente de sincronización', summary.pending, '#475569') +
                sCard(summary.inactive + ' inactivas', summary.inactive, '#64748B') +
                sCard('Promesas vencidas', summary.overdue, '#DC2626') +
                sCard('Tasa vencidos', pctFmt(summary.overdue_rate), '#B91C1C') +
                sCard('Contactos estancados', summary.stale_contacts, '#D97706') +
                '</div>';

            html += '<p class="text-secondary text-sm mb-4">Ventana de actividad: <strong>' + escapeHtml(data.date_from) + '</strong> a <strong>' + escapeHtml(data.date_to) + '</strong>. Se considera contacto estancado si no registra SMS, llamada o correo en los ultimos <strong>' + (data.stale_days) + '</strong> dias. Verde = seguimiento al dia; amarillo = alguna promesa vencida o contactos estancados; rojo = cuenta inactiva, tasa alta de vencidos o mayoria de contactos estancados.</p>';

            // ---- By team ----
            var teamRows = teams.map(function(t) {
                return '<tr><td><strong>' + escapeHtml(t.team_name) + '</strong></td>' +
                    '<td style="text-align:center;">' + t.accounts + '</td>' +
                    '<td style="text-align:right;">' + t.total_contacts + '</td>' +
                    '<td style="text-align:right;">' + t.promised + '</td>' +
                    '<td style="text-align:right;color:#DC2626;font-weight:600;">' + t.overdue + '</td>' +
                    '<td style="text-align:right;color:#B91C1C;">' + pctFmt(t.overdue_rate) + '</td>' +
                    '<td style="text-align:right;color:#D97706;">' + t.stale_contacts + ' (' + pctFmt(t.stale_rate) + ')</td>' +
                    '<td style="text-align:right;">' + t.actions_total + '</td>' +
                    '<td>' + riskBadge(t.risk) + '</td>' +
                    '<td><button class="btn btn-ghost btn-sm" onclick="state.workQuality.team=' + t.team_id + ';renderWorkQuality(document.getElementById(\'page-content\'))">Ver</button></td></tr>';
            }).join('');
            html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Resumen por Equipo</h3><span class="badge header-badge" style="background:var(--primary);color:#fff;">' + teams.length + ' equipos</span></div><div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>Equipo</th><th style="text-align:center;">Cuentas</th><th style="text-align:right;">Contactos</th>' +
                '<th style="text-align:right;">Promesas</th><th style="text-align:right;">Vencidas</th><th style="text-align:right;">% venc.</th>' +
                '<th style="text-align:right;">Estancados</th><th style="text-align:right;">Acciones</th><th>Riesgo</th><th></th></tr></thead><tbody>' +
                (teamRows || '<tr><td colspan="10" style="text-align:center;">Sin datos</td></tr>') + '</tbody></table></div></div></div>';

            // ---- By account ----
            var acctRows = accounts.map(function(a) {
                var idCell = '<strong>' + escapeHtml(a.full_name || a.username) + '</strong><br><small class="text-secondary">' +
                    escapeHtml(a.username) + ' · eq ' + a.team_id + '</small>';
                return '<tr><td>' + idCell + '</td>' +
                    '<td style="text-align:right;">' + a.total_contacts + '</td>' +
                    '<td style="text-align:right;color:#DC2626;font-weight:600;">' + a.overdue + (a.overdue_days_max ? ' <small>(+' + a.overdue_days_max + 'd)</small>' : '') + '</td>' +
                    '<td style="text-align:right;color:#B91C1C;">' + pctFmt(a.overdue_rate) + '</td>' +
                    '<td style="text-align:right;">' + a.promised_done + '</td>' +
                    '<td style="text-align:right;">' + a.upcoming + '</td>' +
                    '<td style="text-align:right;color:#D97706;">' + a.stale_contacts + ' (' + pctFmt(a.stale_rate) + ')</td>' +
                    '<td style="text-align:right;">' + a.sms_actions + '</td><td style="text-align:right;">' + a.voice_actions + '</td>' +
                    '<td style="text-align:right;">' + a.mail_actions + '</td>' +
                    '<td class="text-secondary text-sm">' + (a.last_touch ? escapeHtml(a.last_touch) : '-') + '</td>' +
                    '<td>' + riskBadge(a.risk) +
                    (a.pending ? ' ' + escapeHtml(a.coverage_gaps.join(', ').toUpperCase()) :
                        a.inactive ? '<br><small>Sin actividad</small>' : '') + '</td>' +
                    '<td><button class="btn btn-ghost btn-sm" onclick="showOverdueDetail(' + a.user_id + ')">Detalle</button></td></tr>';
            }).join('');
            html += '<div class="card mb-4"><div class="card-header card-header-wrap"><h3 style="margin:0;">Detalle por Cuenta</h3><span class="badge header-badge" style="background:var(--secondary);color:#fff;">' + accounts.length + ' cuentas</span></div><div class="card-body"><div class="table-container"><table><thead><tr>' +
                '<th>Cuenta</th><th style="text-align:right;">Contactos</th>' +
                '<th style="text-align:right;">Vencidas</th><th style="text-align:right;">% venc.</th>' +
                '<th style="text-align:right;">Cumplidas</th><th style="text-align:right;">Proximas</th>' +
                '<th style="text-align:right;">Estancados</th>' +
                '<th style="text-align:right;">SMS</th><th style="text-align:right;">Voz</th><th style="text-align:right;">Mail</th>' +
                '<th>Ult. contacto</th><th>Riesgo</th><th></th></tr></thead><tbody>' +
                (acctRows || '<tr><td colspan="13" style="text-align:center;">Sin datos</td></tr>') + '</tbody></table></div></div></div>';

            state.workQualityData = data;
            container.innerHTML = html;
        } catch (err) { if (!pendingView?.isConnected) return;
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
        }
    }

    function showOverdueDetail(userId) {
        var data = state.workQualityData;
        if (!data) return;
        var a = (data.accounts || []).find(function(x) { return x.user_id === userId; });
        if (!a) return;
        var title = 'Promesas vencidas - ' + (a.full_name || a.username);
        var rows = (a.overdue_list || []).map(function(o) {
            return '<tr><td><strong>' + escapeHtml(o.name) + '</strong><br><small class="text-secondary">' + escapeHtml(o.phone) + '</small></td>' +
                '<td>' + escapeHtml(o.promised_at) + '</td>' +
                '<td data-ui style="color:#DC2626;font-weight:600;">+' + o.overdue_days + ' dias</td>' +
                '<td class="text-secondary text-sm">' + escapeHtml(o.note || '-') + '</td></tr>';
        }).join('');
        showModal(title, '<div class="table-container"><table><thead><tr><th>Contacto</th><th>Prometido para</th><th>Atraso</th><th>Nota</th></tr></thead><tbody>' +
            (rows || '<tr><td colspan="4" style="text-align:center;">Sin promesas vencidas</td></tr>') + '</tbody></table></div>' +
            '<div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cerrar</button></div>');
    }

    function drawDailyChart(labels, values) {
        var canvas = document.getElementById('dailyChart');
        if (!canvas) return;
        var ctx = canvas.getContext('2d');
        var dpr = window.devicePixelRatio || 1;
        var rect = canvas.parentElement.getBoundingClientRect();
        canvas.width = rect.width * dpr;
        canvas.height = 280 * dpr;
        canvas.style.width = rect.width + 'px';
        canvas.style.height = '280px';
        ctx.scale(dpr, dpr);

        var w = rect.width;
        var h = 280;
        var pad = { top: 20, right: 20, bottom: 40, left: 50 };
        var chartW = w - pad.left - pad.right;
        var chartH = h - pad.top - pad.bottom;

        var maxVal = Math.max.apply(null, values) || 1;
        maxVal = Math.ceil(maxVal * 1.2);

        ctx.clearRect(0, 0, w, h);

        // Grid lines
        ctx.strokeStyle = '#E2E8F0';
        ctx.lineWidth = 1;
        ctx.fillStyle = '#64748B';
        ctx.font = '11px Inter, system-ui, sans-serif';
        ctx.textAlign = 'right';
        for (var i = 0; i <= 4; i++) {
            var y = pad.top + chartH - (chartH * i / 4);
            var val = Math.round(maxVal * i / 4);
            ctx.beginPath();
            ctx.moveTo(pad.left, y);
            ctx.lineTo(w - pad.right, y);
            ctx.stroke();
            ctx.fillText(val, pad.left - 8, y + 4);
        }

        // X labels
        ctx.textAlign = 'center';
        var step = Math.max(1, Math.floor(labels.length / 7));
        for (var i = 0; i < labels.length; i += step) {
            var x = pad.left + (chartW * i / (labels.length - 1 || 1));
            ctx.fillText(labels[i], x, h - 10);
        }

        // Line
        ctx.strokeStyle = '#2563EB';
        ctx.lineWidth = 2.5;
        ctx.lineJoin = 'round';
        ctx.beginPath();
        for (var i = 0; i < values.length; i++) {
            var x = pad.left + (chartW * i / (values.length - 1 || 1));
            var y = pad.top + chartH - (chartH * values[i] / maxVal);
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.stroke();

        // Area fill
        ctx.lineTo(pad.left + chartW, pad.top + chartH);
        ctx.lineTo(pad.left, pad.top + chartH);
        ctx.closePath();
        ctx.fillStyle = 'rgba(37, 99, 235, 0.08)';
        ctx.fill();

        // Dots
        for (var i = 0; i < values.length; i++) {
            var x = pad.left + (chartW * i / (values.length - 1 || 1));
            var y = pad.top + chartH - (chartH * values[i] / maxVal);
            ctx.beginPath();
            ctx.arc(x, y, 3.5, 0, Math.PI * 2);
            ctx.fillStyle = '#2563EB';
            ctx.fill();
            ctx.strokeStyle = '#fff';
            ctx.lineWidth = 2;
            ctx.stroke();
        }
    }


    // ============================================================
    // Team Statistics (Admin only)
    // ============================================================
    async function renderTeamStats(container) {
        if (state.user.role !== 'admin') { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
        container.innerHTML = loadingHtml();
        const pendingView = container.firstElementChild;
        try {
            var data = await api('/api/admin/team-stats');
            if (!pendingView?.isConnected) return;
            var s = data.summary;
            var teams = data.teams;

            // Summary cards
            var cardsHtml = '<div class="stats-grid" style="grid-template-columns:repeat(5,1fr);margin-bottom:20px;">' +
                '<div class="stat-card"><div class="stat-value">' + s.total_teams + '</div><div class="stat-label">Equipos</div></div>' +
                '<div class="stat-card"><div class="stat-value">' + s.total_members + '</div><div class="stat-label">Miembros totales</div></div>' +
                '<div class="stat-card"><div class="stat-value">' + s.total_sms + '</div><div class="stat-label">Total SMS</div></div>' +
                '<div class="stat-card"><div class="stat-value" style="color:var(--success);">' + s.today_sms + '</div><div class="stat-label">Hoy</div></div>' +
                '<div class="stat-card"><div class="stat-value">' + s.success_rate + '%</div><div class="stat-label">Tasa de exito</div></div>' +
                '</div>';

            // Chart
            var chartHtml = '<div class="card mb-4"><div class="card-header"><h3>Envios diarios por equipo (ultimos 30 dias)</h3></div><div class="card-body" style="padding:16px;"><canvas id="teamStatsChart" height="120"></canvas></div></div>';

            // Team table
            var rows = '';
            if (teams.length === 0) {
                rows = '<tr><td colspan="8" class="empty-state">No hay equipos registrados</td></tr>';
            } else {
                teams.forEach(function(t) {
                    var statusBadge = t.is_active ? '<span class="badge badge-green">Activo</span>' : '<span class="badge badge-red">Inactivo</span>';
                    var limitText = t.daily_limit > 0 ? t.daily_limit : '<span class="text-secondary">Sin limite</span>';
                    var rateClass = t.success_rate >= 90 ? 'badge-green' : (t.success_rate >= 70 ? 'badge-orange' : 'badge-red');
                    rows += '<tr>' +
                        '<td><strong>' + escapeHtml(t.team_name) + '</strong><br><small class="text-secondary">' + escapeHtml(t.username) + '</small></td>' +
                        '<td>' + statusBadge + '</td>' +
                        '<td style="text-align:center;">' + t.member_count + '</td>' +
                        '<td style="text-align:center;">' + limitText + '</td>' +
                        '<td style="text-align:right;font-weight:600;">' + t.total_sms + '</td>' +
                        '<td style="text-align:right;color:var(--success);">' + t.today_sms + '</td>' +
                        '<td style="text-align:right;color:var(--danger);">' + t.failed_sms + '</td>' +
                        '<td style="text-align:right;"><span class="badge ' + rateClass + '">' + t.success_rate + '%</span></td>' +
                        '</tr>';
                });
            }

            var tableHtml = '<div class="card"><div class="table-container"><table>' +
                '<thead><tr>' +
                '<th>Equipo</th><th>Estado</th><th style="text-align:center;">Miembros</th><th style="text-align:center;">Tope SMS compartido por miembro</th>' +
                '<th style="text-align:right;">Total SMS</th><th style="text-align:right;">Hoy</th><th style="text-align:right;">Fallidos</th><th style="text-align:right;">Exito</th>' +
                '</tr></thead><tbody>' + rows + '</tbody></table></div></div>';

            container.innerHTML = '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Estadisticas por Equipo</h1></div>' + cardsHtml + chartHtml + tableHtml;

            // Draw chart - stacked area for all teams
            drawTeamStatsChart(teams);
        } catch (err) { if (!pendingView?.isConnected) return;
            container.innerHTML = '<div class="empty-state"><h3>Error al cargar</h3><p>' + escapeHtml(err.message) + '</p></div>';
        }
    }

    function drawTeamStatsChart(teams) {
        var canvas = document.getElementById('teamStatsChart');
        if (!canvas || teams.length === 0) return;
        var ctx = canvas.getContext('2d');
        var dpr = window.devicePixelRatio || 1;
        var rect = canvas.getBoundingClientRect();
        canvas.width = rect.width * dpr;
        canvas.height = rect.height * dpr;
        ctx.scale(dpr, dpr);
        var W = rect.width, H = rect.height;
        var pad = { top: 20, right: 20, bottom: 40, left: 50 };
        var chartW = W - pad.left - pad.right;
        var chartH = H - pad.top - pad.bottom;

        // Get days from first team's daily_chart
        var days = teams[0].daily_chart.map(function(d) { return d.day; });
        var n = days.length;

        // Find max value
        var maxVal = 1;
        teams.forEach(function(t) {
            t.daily_chart.forEach(function(d) { if (d.total > maxVal) maxVal = d.total; });
        });
        maxVal = Math.ceil(maxVal * 1.1);

        // Colors for each team
        var colors = ['#2563EB', '#10B981', '#F59E0B', '#EF4444', '#8B5CF6', '#EC4899', '#06B6D4', '#84CC16'];

        // Clear
        ctx.clearRect(0, 0, W, H);

        // Grid lines
        ctx.strokeStyle = '#E2E8F0';
        ctx.lineWidth = 0.5;
        for (var i = 0; i <= 4; i++) {
            var y = pad.top + chartH - (chartH * i / 4);
            ctx.beginPath(); ctx.moveTo(pad.left, y); ctx.lineTo(pad.left + chartW, y); ctx.stroke();
            ctx.fillStyle = '#64748B'; ctx.font = '11px Inter, sans-serif'; ctx.textAlign = 'right';
            ctx.fillText(Math.round(maxVal * i / 4), pad.left - 8, y + 4);
        }

        // X-axis labels (every 5 days)
        ctx.textAlign = 'center'; ctx.fillStyle = '#64748B'; ctx.font = '10px Inter, sans-serif';
        for (var i = 0; i < n; i += 5) {
            var x = pad.left + (chartW * i / (n - 1));
            ctx.fillText(days[i].substring(5), x, H - pad.bottom + 18);
        }
        // Last day
        var lastX = pad.left + chartW;
        ctx.fillText(days[n-1].substring(5), lastX, H - pad.bottom + 18);

        // Draw lines for each team
        teams.forEach(function(team, ti) {
            var color = colors[ti % colors.length];
            ctx.strokeStyle = color;
            ctx.lineWidth = 2;
            ctx.beginPath();
            team.daily_chart.forEach(function(d, di) {
                var x = pad.left + (chartW * di / (n - 1));
                var y = pad.top + chartH - (chartH * d.total / maxVal);
                if (di === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
            });
            ctx.stroke();

            // Draw dots
            ctx.fillStyle = color;
            team.daily_chart.forEach(function(d, di) {
                if (d.total > 0) {
                    var x = pad.left + (chartW * di / (n - 1));
                    var y = pad.top + chartH - (chartH * d.total / maxVal);
                    ctx.beginPath(); ctx.arc(x, y, 3, 0, Math.PI * 2); ctx.fill();
                }
            });
        });

        // Legend
        var legendX = pad.left + 10;
        var legendY = pad.top + 5;
        teams.forEach(function(team, ti) {
            var color = colors[ti % colors.length];
            ctx.fillStyle = color;
            ctx.fillRect(legendX, legendY + ti * 18, 12, 12);
            ctx.fillStyle = '#1E293B'; ctx.font = '11px Inter, sans-serif'; ctx.textAlign = 'left';
            ctx.fillText(team.team_name, legendX + 16, legendY + ti * 18 + 10);
        });
    }

    async function ensureBubblePermissions() {
        if (!window.MobileNative || !MobileNative.getFloatingPlugin) {
            showToast('El widget flotante solo está disponible en la app Android', 'warning');
            return false;
        }
        try {
            var granted = await MobileNative.requestOverlayPermission();
            if (!granted) {
                showToast('Concede el permiso de "mostrar sobre otras apps"', 'warning');
                return false;
            }
            var batteryOk = await MobileNative.isIgnoringBatteryOptimizations();
            if (!batteryOk && MobileNative.openBatterySettings) {
                await MobileNative.openBatterySettings();
                showToast('Permite la ejecución en segundo plano para mantener el widget', 'info');
            }
            return true;
        } catch (e) {
            showToast(e.message || 'No se pudieron solicitar los permisos', 'error');
            return false;
        }
    }

    async function toggleSystemBubble() {
        if (!window.MobileNative || !MobileNative.getFloatingPlugin) {
            showToast('El widget flotante solo está disponible en la app Android', 'warning');
            return;
        }
        try {
            var running = await MobileNative.isBubbleRunning();
            if (running) {
                await MobileNative.stopBubble();
                showToast('Widget flotante desactivado', 'success');
            } else {
                var ok = await ensureBubblePermissions();
                if (!ok) return;
                await MobileNative.startBubble(window.location.origin);
                showToast('Widget flotante activado', 'success');
            }
            if (typeof refreshBubbleToggle === 'function') refreshBubbleToggle();
        } catch (e) {
            showToast(e.message || 'No se pudo activar el widget', 'error');
        }
    }

    async function refreshBubbleToggle() {
        var btn = document.getElementById('bubble-toggle-btn');
        if (!btn || !window.MobileNative) return;
        try {
            var running = await MobileNative.isBubbleRunning();
            btn.textContent = running ? 'Desactivar widget flotante' : 'Activar widget flotante';
            btn.className = running ? 'btn btn-danger' : 'btn btn-primary';
            // Hide the in-app FAB while the native system bubble is active (avoid two FABs).
            if (typeof MobileNative.syncInAppFab === 'function') MobileNative.syncInAppFab();
        } catch (e) {}
    }

    async function runBubbleDiagnostic() {
        var info = document.getElementById('bubble-info');
        if (!window.MobileNative || !MobileNative.getFloatingPlugin) {
            if (info) info.innerHTML = '<div class="alert alert-warning">Plugin nativo no disponible. Abre esta página desde la app Android.</div>';
            return;
        }
        if (info) info.innerHTML = '<div class="alert alert-info">Ejecutando diagnóstico…</div>';
        try {
            var echo = await MobileNative.echoBubble();
            var diag = await MobileNative.diagnoseBubble();
            console.log('[BubbleDiagnostic]', echo, diag);
            if (!diag || diag.available === false) {
                if (info) info.innerHTML = '<div class="alert alert-danger">El plugin no responde. Razón: ' + escapeHtml(diag && diag.reason || 'desconocida') + '</div>';
                return;
            }
            var lines = [];
            lines.push('Paquete: ' + (diag.package || '-'));
            lines.push('SDK Android: ' + (diag.sdk || '-'));
            lines.push('Permiso "mostrar encima": ' + (diag.overlayGranted ? '✅ concedido' : '❌ denegado'));
            lines.push('Permiso notificaciones: ' + (diag.notificationsGranted ? '✅ concedido' : '❌ denegado'));
            lines.push('Exento de optimización de batería: ' + (diag.ignoringBattery ? '✅ sí' : '❌ no'));
            lines.push('Servicio ejecutándose: ' + (diag.serviceRunning ? '✅ sí' : '❌ no'));
            lines.push('URL del servidor: ' + (diag.serverUrl || '-'));
            if (info) info.innerHTML = '<div class="alert alert-' + (diag.overlayGranted && diag.serviceRunning ? 'success' : 'warning') + '" style="white-space:pre-line;font-family:monospace;font-size:12px">' + escapeHtml(lines.join('\n')) + '</div>';
        } catch (e) {
            if (info) info.innerHTML = '<div class="alert alert-danger">Error: ' + escapeHtml(e.message || String(e)) + '</div>';
        }
    }

    return {
        renderUserUsage, renderMyAccount, renderMyTeam, renderAllTeams, renderTeamStats,
        renderSettlement, renderWorkQuality,
        handlers: {
            applyAllTeamsFilter, applyMyTeamFilter, applyUsageFilter, clearAllTeamsFilters,
            clearUsageFilters, ensureBubblePermissions, exportAllTeamsStats, handleAllTeamsDateFrom,
            handleAllTeamsDateTo, handleMyTeamDateFrom, handleMyTeamDateTo, handleUsageDateFrom,
            handleUsageDateTo, renderMyAccount, renderSettlement, renderWorkQuality, resetMyTeamFilters,
            runBubbleDiagnostic, setAllTeamsToday, setMyTeamTab, setMyTeamToday, setUsageToday,
            showOverdueDetail, toggleSystemBubble
        }
    };
}
