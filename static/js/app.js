// Native confirmation dialogs are outside the DOM translation pass.
function panelConfirm(message) {
    return window.confirm(window.panelText ? window.panelText(message) : message);
}

/* ============================================================
   SMS Marketing Platform - Frontend Application
   ============================================================ */

configureApi({
    expired: handleSessionExpiry,
    schedule: scheduleEmployeeExpiry,
    requireShift: user => WorkWatch.required(user)
});

// ============================================================
// API Helper
// ============================================================
let isHandlingSessionExpiry = false;

async function handleSessionExpiry(message) {
    clearExtensionPanel();
    if (isHandlingSessionExpiry) return;
    isHandlingSessionExpiry = true;
    state.user = null;
    showLogin();
    const errorEl = document.getElementById('login-error');
    if (errorEl) {
        errorEl.textContent = message || 'Tu sesion ha expirado. Inicia sesion nuevamente.';
        errorEl.style.display = 'block';
    }
    try { await fetch('/api/auth/logout', { method: 'POST', credentials: 'include' }); } catch (e) {}
    isHandlingSessionExpiry = false;
}

let employeeExpiryTimer, employeeExpiryAt;
function scheduleEmployeeExpiry(user) {
    clearTimeout(employeeExpiryTimer);
    employeeExpiryAt = 0;
    if (user?.role !== 'team_member' || !user.logout_at) return;
    const delay = Math.max(0,user.logout_at-user.server_ms);
    employeeExpiryAt = Date.now()+delay;
    // Recheck the signed session, never log out a new login in a different tab.
    employeeExpiryTimer = setTimeout(()=>location.reload(),delay);
}
document.addEventListener('visibilitychange',()=>{
    if (!document.hidden && employeeExpiryAt && Date.now()>=employeeExpiryAt) location.reload();
});

// ============================================================
// Utilities
// ============================================================
// Reusable loading placeholder for page containers.
function loadingHtml() {
    return '<div class="text-center text-secondary">Cargando...</div>';
}

// Admin-only guard used by hash-router cases: renders denial + returns false
// when the caller is not a system admin, so the caller can `break`.
function requireAdmin(content) {
    if (!state.user || state.user.role !== 'admin') {
        renderAccessDenied(content);
        return false;
    }
    return true;
}

// Available message/template variables. Click on a chip to insert it at the
// textarea's caret position (or at the end if the field is not focused).
const TEMPLATE_VARS = [
    { token: '{nombre}', label: 'Nombre' },
    { token: '{telefono}', label: 'Telefono' },
    { token: '{app_name}', label: 'APP' },
    { token: '{amount}', label: 'Monto' },
    { token: '{discount}', label: 'Descuento' },
    { token: '{payment_link}', label: 'Link de pago' }
];

function variableChips(targetId) {
    return '<span class="var-chips-label">Variables:</span> ' +
        TEMPLATE_VARS.map(function (v) {
            return '<button type="button" class="var-chip" onclick="insertTemplateVariable(\'' + targetId + '\', \'' + v.token + '\')" title="' + v.label + '">' + v.token + '</button>';
        }).join('');
}

function insertTemplateVariable(targetId, token) {
    var el = document.getElementById(targetId);
    if (!el) return;
    el.focus();
    var start = el.selectionStart != null ? el.selectionStart : el.value.length;
    var end = el.selectionEnd != null ? el.selectionEnd : el.value.length;
    el.value = el.value.slice(0, start) + token + el.value.slice(end);
    var pos = start + token.length;
    el.setSelectionRange(pos, pos);
    el.dispatchEvent(new Event('input', { bubbles: true }));
}

// Payment links accept free text (no URL format enforced on input). For the
// open-link action, prepend https:// when the stored value has no scheme so a
// bare value like "liga.com/pago" opens correctly instead of as a relative path.
function normalizePaymentLink(link) {
    var v = String(link || '').trim();
    if (!v) return '';
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(v)) return v;
    return 'https://' + v;
}

function formatCost(value) {
    const n = Number(value);
    const safe = isFinite(n) ? n : 0;
    return safe.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function formatPrice(value) {
    const n = Number(value);
    return isFinite(n) ? n.toFixed(4) : '0.0000';
}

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

function timeAgo(dateStr) {
    var d = parseAppDate(dateStr);
    if (!d) return '-';
    try {
        const now = new Date();
        const diff = Math.floor((now - d) / 1000);
        if (diff < 60) return 'Hace ' + diff + 's';
        if (diff < 3600) return 'Hace ' + Math.floor(diff / 60) + 'm';
        if (diff < 86400) return 'Hace ' + Math.floor(diff / 3600) + 'h';
        if (diff < 604800) return 'Hace ' + Math.floor(diff / 86400) + 'd';
        return d.toLocaleDateString('es-ES', { day: '2-digit', month: '2-digit', year: 'numeric', timeZone: APP_TZ });
    } catch { return dateStr; }
}

function getStatusBadge(status) {
    const map = {
        sent: '<span class="badge badge-blue">Aceptado</span>',
        delivered: '<span class="badge badge-green">Entregado</span>',
        failed: '<span class="badge badge-red">Fallido</span>',
        pending: '<span class="badge badge-yellow">Pendiente</span>',
        verifying: '<span class="badge badge-orange">En verificacion</span>',
        scheduled: '<span class="badge badge-blue">Programado</span>'
    };
    return map[status] || '<span class="badge badge-gray">' + escapeHtml(status) + '</span>';
}

// Latest Infinity call result.
function lastCallCell(lc) {
    if (!lc || !lc.result) return '';
    var palette = {
        'Contestada': ['#065F46', '#D1FAE5'],
        'Ocupado': ['#92400E', '#FEF3C7'],
        'Sin respuesta': ['#9A3412', '#FFEDD5'],
        'Fallida': ['#991B1B', '#FEE2E2'],
        'Rechazada': ['#991B1B', '#FEE2E2'],
        'Cancelada': ['#374151', '#E5E7EB'],
        'Timbrando': ['#1E40AF', '#DBEAFE'],
        'Iniciada': ['#1E40AF', '#DBEAFE'],
        'Pendiente': ['#1E40AF', '#DBEAFE'],
        'Desconocido': ['#374151', '#E5E7EB']
    };
    var p = palette[lc.result] || palette['Desconocido'];
    var when = lc.at ? formatShortDateTime(lc.at) : '';
    var via = 'Llamada';
    var dur = (lc.result === 'Contestada' && lc.duration) ? ' (' + formatDuration(lc.duration) + ')' : '';
    var title = 'Ultima llamada (' + via + '): ' + lc.result + dur + (when ? ' · ' + when : '');
    return '<span class="last-call-badge" title="' + escapeHtml(title) + '" ' +
        'style="display:inline-flex;align-items:center;gap:4px;margin-top:4px;padding:2px 8px;border-radius:999px;' +
        'background:' + p[1] + ';color:' + p[0] + ';font-weight:600;font-size:11px;">' +
        '<span style="width:6px;height:6px;border-radius:50%;background:' + p[0] + ';"></span>' +
        escapeHtml(lc.result) + '</span>';
}

function renderPagination(data, type) {
    if (data.total_pages <= 1) return '';
    const info = `Mostrando ${((data.page - 1) * data.per_page) + 1}-${Math.min(data.page * data.per_page, data.total)} de ${data.total}`;
    let buttons = '';
    buttons += `<button ${data.page <= 1 ? 'disabled' : ''} onclick="changePage('${type}', ${data.page - 1})">Anterior</button>`;
    const start = Math.max(1, data.page - 2);
    const end = Math.min(data.total_pages, data.page + 2);
    for (let i = start; i <= end; i++) {
        buttons += `<button class="${i === data.page ? 'active' : ''}" onclick="changePage('${type}', ${i})">${i}</button>`;
    }
    buttons += `<button ${data.page >= data.total_pages ? 'disabled' : ''} onclick="changePage('${type}', ${data.page + 1})">Siguiente</button>`;
    return `<div class="pagination"><span class="pagination-info">${info}</span><div class="pagination-buttons">${buttons}</div></div>`;
}

function recordsPagination(data, type) {
    return renderPagination(data, type) ||
        '<div class="pagination"><span class="pagination-info">Total: ' + data.total + '</span></div>';
}

function changePage(type, page) {
    if (type === 'activity') { state.activity.page = page; return recordsView('renderActivityFeed'); }
    if (type === 'contacts') { state.contacts.page = page; renderContacts(document.getElementById('page-content')); }
    else if (type === 'records') { state.records.page = page; recordsView('renderRecords'); }
    else if (type === 'contentSearch') { state.contentSearch.page = page; recordsView('renderContentSearch'); }
    else if (type === 'emailRecords') { state.emailRecords.page = page; pageAction('email', 'loadEmailRecords', []); }
    else if (type === 'emailReplies') { state.emailReplies.page = page; pageAction('email', 'loadEmailReplies', []); }
}

// ============================================================
// Toast Notifications
// ============================================================
function showToast(message, type = 'info') {
    const container = document.getElementById('toast-container');
    const toast = document.createElement('div');
    toast.className = 'toast ' + type;
    toast.textContent = message;
    container.appendChild(toast);
    setTimeout(function() {
        toast.style.opacity = '0';
        toast.style.transform = 'translateX(20px)';
        toast.style.transition = '200ms ease';
        setTimeout(function() { toast.remove(); }, 200);
    }, 3000);
}

// ============================================================
// Copy text to the clipboard with a fallback for older webviews / Android.
function copySmsContent(text, btn) {
  function done() {
    showToast('Mensaje copiado', 'success');
    if (btn) {
      var old = btn.innerHTML;
      btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg>';
      setTimeout(function() { btn.innerHTML = old; }, 1200);
    }
  }
  function fallback() {
    try {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      done();
    } catch (e) { showToast('No se pudo copiar', 'error'); }
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else {
    fallback();
  }
}

// ============================================================
// Mobile helpers
// ============================================================
function applyMobileTableLabels(root) {
    if (window.innerWidth > 640) return;
    const scope = root || document;
    scope.querySelectorAll('table.data-table').forEach(table => {
        const headers = Array.from(table.querySelectorAll('thead th')).map(th => th.textContent.trim());
        if (!headers.length) return;
        table.querySelectorAll('tbody tr').forEach(row => {
            Array.from(row.children).forEach((cell, idx) => {
                if (!cell.getAttribute('data-label') && headers[idx]) {
                    cell.setAttribute('data-label', headers[idx]);
                }
            });
        });
    });
}

// ============================================================
// Modal
// ============================================================
function clearExtensionPanel() {
    document.getElementById('own-extension')?.remove();
}

async function showOwnExtension() {
    const viewer = state.user;
    if (viewer?.role !== 'team_member') return;
    showModal(smsText('Mi extensión', '我的分机'), '<div id="own-extension">…</div>');
    const panel = document.getElementById('own-extension');
    const current = () => panel.isConnected && state.user === viewer;
    try {
        const d = await api('/api/my-extension', {cache:'no-store'});
        if (!current()) return;
        panel.replaceChildren();
        for (const [key, label] of [['number',smsText('Cuenta','分机账号')],['password',smsText('Contraseña','分机密码')]]) {
            const row = document.createElement('div');
            row.style.cssText = 'display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:12px 0';
            const value = document.createElement('input');
            value.readOnly = true;
            value.setAttribute('aria-label', label);
            value.style.cssText = 'flex:1;min-width:120px;padding:8px';
            value.type = key === 'password' ? 'password' : 'text';
            value.value = d[key] || '';
            value.placeholder = smsText('Sin cargar','尚未上传');
            row.append(label, value);
            function action(title, fn) {
                const btn = document.createElement('button');
                btn.className = 'btn btn-secondary btn-sm';
                btn.textContent = title;
                btn.onclick = fn;
                row.append(btn);
                btn.disabled = !d[key];
            }
            if (key === 'password') action(smsText('Mostrar','显示'), e => {
                value.type = value.type === 'password' ? 'text' : 'password';
                e.target.textContent = value.type === 'password' ? smsText('Mostrar','显示') : smsText('Ocultar','隐藏');
            });
            action(smsText('Copiar','复制'), async () => {
                try {
                    const fresh = await api('/api/my-extension', {cache:'no-store'});
                    if (!current()) return;
                    if (fresh.number !== d.number || fresh[key] !== d[key]) return showOwnExtension();
                    try {
                        await navigator.clipboard.writeText(fresh[key]);
                    } catch {
                        const temp = document.createElement('textarea');
                        temp.style.cssText = 'position:fixed;opacity:0';
                        temp.value = fresh[key];
                        panel.append(temp);
                        try {
                            temp.select();
                            if (!document.execCommand('copy')) throw Error();
                        } finally { temp.remove(); }
                    }
                    showToast(smsText('Copiado','已复制'),'success');
                } catch {
                    if (current()) panel.textContent = smsText('Vuelva a abrir su extensión','请重新打开我的分机');
                }
            });
            panel.append(row);
        }
        setTimeout(() => { if (current()) hideModal(); }, 60000);
    } catch (err) { if (current()) panel.textContent = err.message; }
}
document.addEventListener('visibilitychange', () => {
    if (document.hidden && document.getElementById('own-extension')) hideModal();
});

function clearBatch() {
    const form = document.querySelector('#modal-body form[data-batch]');
    if (form) {
        form.dispatchEvent(new Event('discard'));
        form.remove();
    }
}

window.addEventListener('pagehide', clearBatch);

function showModal(title, bodyHtml) {
    clearBatch();
    document.getElementById('modal-title').textContent = title;
    document.getElementById('modal-body').innerHTML = bodyHtml;
    document.getElementById('modal-overlay').style.display = 'flex';
}

function hideModal() {
    const entry = document.getElementById('quick-entry');
    if (entry?.dataset.saving === 'true') return;
    entry?.remove();
    clearExtensionPanel();
    if (document.querySelector('#modal-body form[data-batch] [data-busy]')) return;
    clearBatch();
    document.getElementById('modal-overlay').style.display = 'none';
}

function closeModal(event) {
    // Safe both as an overlay click handler (event passed) and as a plain
    // programmatic close (no args, e.g. after a successful form save).
    if (!event || event.target === document.getElementById('modal-overlay')) hideModal();
}

// ============================================================
// Auth
// ============================================================
document.getElementById('login-form').addEventListener('submit', async function(e) {
    e.preventDefault();
    var username = document.getElementById('login-username').value.trim();
    var password = document.getElementById('login-password').value;
    var errorEl = document.getElementById('login-error');
    errorEl.style.display = 'none';
    try {
        var data = await api('/api/auth/login', { method: 'POST', body: { username: username, password: password } });
        state.user = (await api('/api/auth/me')).user;
        showMainApp();
    } catch (err) {
        errorEl.textContent = err.message;
        errorEl.style.display = 'block';
    }
});

async function checkAuth() {
    // Embedded bubble panel: skip sidebar/dashboard, render the compact
    // quick-send view directly inside the native WebView panel.
    var isEmbed = (window.location.hash || '').indexOf('#/quick-send-embed') === 0;
    if (isEmbed) {
        try {
            var d = await api('/api/auth/me');
            state.user = d.user;
            renderQuickSendEmbed();
        } catch (e) {
            renderEmbedLogin();
        }
        return;
    }
    try {
        var data = await api('/api/auth/me');
        state.user = data.user;
        showMainApp();
    } catch (e) {
        showLogin();
    }
}

function goLogin() {
    document.getElementById('public-banner') && (document.getElementById('public-banner').style.display = 'none');
    document.getElementById('main-layout').classList.remove('public-mode');
    // Unset any residual "public page" page name so login lands on dashboard.
    state.currentPage = 'dashboard';
    showLogin();
}

function showLogin() {
    scheduleEmployeeExpiry(null);
    WorkWatch.clear();
    clearExtensionPanel();
    document.querySelectorAll('dialog.sms-check').forEach(d=>d.close());
    clearBatch();
    if (document.body.classList.contains('embed-body')) return renderEmbedLogin();
    if (['/', '/panel'].includes(location.pathname) && /^https?:$/.test(location.protocol) &&
        !window.Capacitor?.isNativePlatform?.()) {
        history.replaceState(history.state, '', '/login' + location.search + location.hash);
    }
    document.getElementById('login-screen').style.display = 'flex';
    document.getElementById('main-layout').style.display = 'none';
}

function showMainApp() {
    if (WorkWatch.required(state.user)) return;
    if (location.pathname === '/login') {
        history.replaceState(history.state, '', '/panel' + location.search + location.hash);
    }
    WorkWatch.mount(state.user);
    clearExtensionPanel();
    document.getElementById('login-screen').style.display = 'none';
    document.getElementById('main-layout').style.display = 'flex';
    document.getElementById('user-name').textContent = state.user.full_name || state.user.username;
    const identity = document.getElementById('user-name');
    const showPhone = state.user.role === 'team_member' && !window.Capacitor?.isNativePlatform?.();
    identity.onclick = showPhone ? showOwnExtension : null;
    identity.style.cursor = showPhone ? 'pointer' : '';
    document.getElementById('my-extension-btn')?.remove();
    if (showPhone) {
        const btn = document.createElement('button');
        btn.id = 'my-extension-btn';
        btn.className = 'btn btn-ghost btn-sm';
        btn.textContent = smsText('Mi extensión','我的分机');
        btn.onclick = showOwnExtension;
        identity.after(btn);
    }
    var roleEl = document.getElementById('user-role');
    roleEl.textContent = state.user.group_lead ? smsText('Líder de grupo','组长') : state.user.role_label || state.user.role;
    var roleBadgeClass = {
        'admin': 'badge badge-blue',
        'team_admin': 'badge badge-green',
        'team_member': 'badge badge-gray'
    };
    roleEl.className = roleBadgeClass[state.user.role] || 'badge badge-gray';

    // Permission-based navigation visibility
    var perms = state.user.permissions || [];
    var role = state.user.role;
    // Fallback defaults: when the backend reports no permissions AND the
    // session does not carry an explicit permsConfigured flag, show core
    // menu items so the sidebar is never blank on fresh databases. The
    // server applies the same fallback; an explicit [] set by an admin is
    // respected because /api/auth/me includes permsConfigured=true.
    if (role !== 'admin' && (!perms || perms.length === 0) &&
        state.user.permsConfigured !== true) {
        if (role === 'team_admin') {
            perms = ['dashboard', 'contacts', 'groups', 'templates', 'send',
                     'records', 'email', 'email-records', 'email-records-team', 'email-replies', 'content-search',
                     'users', 'my-account', 'my-team', 'all-teams', 'retention'];
        } else {
            perms = ['dashboard', 'contacts', 'groups', 'templates', 'send',
                     'records', 'email', 'email-records', 'email-replies', 'my-account'];
        }
    }
    applyRoleSidebar(role, state.user.sidebar, perms, state.user.team_settlement, state.user.agent_voice, state.user.blocked_pages);
    if (role === 'data_agent') {
        closeSidebar();
        return navigateTo(window.location.hash.slice(2) || 'agent-report');
    }
    const requested = window.location.hash.slice(2);
    const known = Array.from(document.querySelectorAll('.sidebar-nav [data-page]')).some(el=>el.dataset.page===requested);
    navigateTo(known ? requested : 'dashboard');
    syncSystemBubble();
}

// Re-check grants on return to a manager tab, without reloading unrelated forms.
let managerRefresh = 0;
async function refreshManagerMenu() {
    const prior = state.user;
    if (prior?.role !== 'team_admin' || document.hidden) return;
    const generation = ++managerRefresh;
    try {
        const {user} = await api('/api/auth/me');
        if (generation !== managerRefresh || state.user !== prior) return;
        if (prior.id !== user.id || prior.role !== user.role) return location.reload();
        // Keep the open editor and in-flight directory requests on the same viewer.
        const before = {...prior};
        Object.assign(prior,user);
        applyRoleSidebar(user.role,user.sidebar,user.permissions,user.team_settlement,false,user.blocked_pages);
        if ((state.currentPage === 'settlement' &&
             (before.team_settlement !== user.team_settlement || before.team_export !== user.team_export)) ||
            (state.currentPage === 'agent-report' &&
             before.permissions.includes('agent-report') !== user.permissions.includes('agent-report')) ||
            user.blocked_pages?.includes(state.currentPage)) navigateTo(state.currentPage);
        if (state.currentPage === 'users') {
            const field = document.querySelector('#add-user-country, #bulk-country');
            if (field?.getClientRects().length && !field.disabled && await usersPage?.refreshAgentPools() && field.isConnected && !field.disabled)
                field.dispatchEvent(new Event('change'));
        }
    } catch (err) {
        if (generation === managerRefresh && state.user === prior && state.currentPage === 'settlement') {
            ++settlementRequest;
            renderAccessDenied(document.getElementById('page-content'));
        }
    }
}
document.addEventListener('visibilitychange', refreshManagerMenu);
window.addEventListener('focus', refreshManagerMenu);

async function logout() {
    clearExtensionPanel();
    clearBatch();
    await api('/api/auth/logout', { method: 'POST', headers:{'X-Work-Exit':'manual','X-Work-User':String(state.user.id)} });
    state.user = null;
    showLogin();
}

function setSidebarOpen(open) {
    var sidebar = document.getElementById('sidebar');
    var backdrop = document.getElementById('sidebar-backdrop');
    if (!sidebar) return;
    sidebar.classList.toggle('open', !!open);
    if (backdrop) {
        backdrop.classList.toggle('show', !!open);
        backdrop.style.display = open ? 'block' : '';
    }
    document.body.classList.toggle('sidebar-open', !!open);
}

function toggleSidebar(forceClose) {
    var sidebar = document.getElementById('sidebar');
    if (!sidebar) return;
    var isOpen = sidebar.classList.contains('open');
    var willOpen = typeof forceClose === 'boolean' ? !forceClose : !isOpen;
    setSidebarOpen(willOpen);
}

function closeSidebar() { setSidebarOpen(false); }

document.addEventListener('click', function(e) {
    var target = e.target;
    if (target && target.closest && target.closest('#sidebar-backdrop')) {
        e.preventDefault();
        closeSidebar();
    }
});

document.addEventListener('keydown', function(e) {
    if (e.key === 'Escape') closeSidebar();
});

document.addEventListener('click', function(e) {
    var target = e.target;
    if (!target || !target.closest) return;
    if (target.closest('.sidebar .nav-item')) closeSidebar();
});

window.addEventListener('resize', function() {
    if (window.innerWidth > 768) closeSidebar();
});

// ============================================================
// Router
// ============================================================
function renderAccessDenied(content) {
    content.innerHTML =
        '<div class="empty-state" style="margin-top:48px;">' +
            '<h3>Acceso denegado</h3>' +
            '<p class="text-secondary">Este modulo esta reservado para el Administrador del Sistema.</p>' +
        '</div>';
}

function navigateTo(page) {
    if (document.getElementById('shift-required')) return;
    usersPage?.cancelSearch();
    // A late response from a previous route may only update its detached view.
    const previous = document.getElementById('page-content');
    const content = previous.cloneNode(false);
    previous.replaceWith(content);
    if (state.user && state.user.role === 'data_agent') {
        closeSidebar();
        if (!state.user.permissions.includes('agent-report')) {
            if (!state.user.agent_voice) return renderAccessDenied(content);
            page = 'voice-cdr';
        } else if (!state.user.agent_voice || page !== 'voice-cdr') page = 'agent-report';
    }
    state.currentPage = page;
    document.querySelectorAll('.nav-item').forEach(function(el) {
        el.classList.toggle('active', el.dataset.page === page);
    });
    closeSidebar();
    if (state.user?.blocked_pages?.includes(page)) return renderAccessDenied(content);
    switch (page) {
        case 'agent-report':
            if (state.user?.role === 'admin' || (['team_admin','data_agent'].includes(state.user?.role)
                && state.user.permissions.includes(page))) renderAgentReport(content);
            else renderAccessDenied(content);
            break;
        case 'dashboard': renderDashboard(content); break;
        case 'contacts': renderContacts(content); break;
        case 'groups':
            if (!state.user || (state.user.role !== 'admin' && !(state.user.permissions||[]).includes('groups'))) {
                renderAccessDenied(content); break;
            }
            renderGroups(content); break;
        case 'templates': pageAction('sms', 'renderTemplates', [content], content); break;
        case 'send': pageAction('sms', 'renderSendSMS', [content], content); break;
        case 'records': pageAction('records', 'renderRecords', [content], content); break;
        case 'email':
            emailView('renderEmailSend', content); break;
        case 'email-records':
            emailView('renderEmailRecords', content, { scope: 'own', title: 'Mis Registros de Correo' }); break;
        case 'email-records-team':
            emailView('renderEmailRecords', content, { scope: 'team', title: 'Registros de Correo del Equipo' }); break;
        case 'email-replies':
            pageAction('email', 'openInbox', [content], content); break;
        case 'email-config':
            if (!requireAdmin(content)) break;
            _configPageMode = 'sms';
            emailView('renderEmailConfig', content); break;
        case 'email-senders':
            emailView('renderEmailSendersPage', content); break;
        case 'email-pricing':
            if (!requireAdmin(content)) break;
            emailView('renderEmailPricing', content); break;
        case 'voice-config':
            if (!requireAdmin(content)) break;
            _configPageMode = 'sms';
            pageAction('voice', 'renderVoiceConfig', [content], content); break;
        case 'api-config':
            if (!requireAdmin(content)) break;
            renderUnifiedConfig(content); break;
        case 'extensions':
            if (!requireAdmin(content)) break;
            pageAction('extensions', 'renderExtensions', [content], content); break;
        case 'extension-stats':
            pageAction('extensions', 'renderExtensionStats', [content], content); break;
        case 'retention':
            if (state.user.role !== 'admin' && state.user.role !== 'team_admin') { renderAccessDenied(content); break; }
            renderRetention(content); break;
        case 'ai-assist': renderAiAssist(content); break;
        case 'content-search': pageAction('records', 'renderContentSearch', [content], content); break;
        case 'users': renderUsers(content, true); break;
        case 'my-account': renderMyAccount(content); break;
        case 'my-team': renderMyTeam(content); break;
        case 'all-teams': renderAllTeams(content); break;
        case 'team-stats': renderTeamStats(content); break;
        case 'settlement':
            if (!(state.user?.role === 'team_admin' && state.user.team_settlement) && !requireAdmin(content)) break;
            renderSettlement(content); break;
        case 'activity':
            if (!requireAdmin(content)) break;
            pageAction('records', 'renderActivityFeed', [content], content); break;
        case 'work-quality':
            if (!requireAdmin(content)) break;
            renderWorkQuality(content); break;
        case 'voice-cdr':
            pageAction('voice', 'renderVoiceCdr', [content], content); break;
        case 'voice-cdr-stats':
            pageAction('voice', 'renderVoiceCdrStats', [content], content); break;
        case 'voice-monitor':
            pageAction('voice', 'renderVoiceMonitor', [content], content); break;
        case 'team-api-select':
            if (!requireAdmin(content)) break;
            renderTeamApiConfig(content); break;
        case 'role-permissions': renderRolePermissions(content); break;
        case 'config':
            _configPageMode = 'sms';
            if (state.user.role === 'team_admin') renderAccessDenied(content);
            else pageAction('sms', 'renderConfig', [content], content);
            break;
        default: renderDashboard(content);
    }
    closeSidebar();
    setTimeout(function() { applyMobileTableLabels(content); }, 0);
}

window.addEventListener('hashchange', function() {
    var hash = window.location.hash.replace('#/', '') || 'dashboard';
    // Sin sesion: solo las paginas publicas de solo lectura pueden mostrarse.
    if (!state.user) {
        if (hash === 'voice-cdr' || hash === 'voice-cdr-stats' || hash === 'extension-stats') {
            navigateTo(hash);
        } else {
            goLogin();
        }
        return;
    }
    navigateTo(hash);
});

// ============================================================
// Dashboard
// ============================================================
async function renderDashboard(container, opts) {
    opts = opts || {};
    container.innerHTML = loadingHtml();
    const pendingView = container.firstElementChild;
    try {
        var isManager = state.user && (state.user.role === 'admin' || state.user.role === 'team_admin');

        // Refresh on role or team changes, even after re-login in this tab.
        if (isManager) {
            try {
                var usersResp = await api('/api/users?page_size=1000');
                if (!pendingView?.isConnected) return;
                state.dashboard.users = (usersResp.users || []).filter(function(u) { return u.is_active; });
            } catch (e) {
                if (!pendingView.isConnected) return;
                state.dashboard.users = [];
            }
            if (!state.dashboard.users.some(u => String(u.id) === String(state.dashboard.userId))) {
                state.dashboard.userId = '';
            }
        }

        if (!isManager) state.dashboard.userId = '';
        var params = new URLSearchParams();
        if (state.dashboard.dateFrom) params.set('date_from', state.dashboard.dateFrom);
        if (state.dashboard.dateTo) params.set('date_to', state.dashboard.dateTo);
        if (state.dashboard.userId) params.set('user_id', state.dashboard.userId);
        if (state.dashboard.hourlyDate) params.set('hourly_date', state.dashboard.hourlyDate);
        params.set('report_tz', state.dashboard.reportTz || 'local');
        if (opts.forceRefresh) params.set('refresh', '1');
        var qs = params.toString();
        var stats = await api('/api/sms/statistics' + (qs ? '?' + qs : ''));
        if (!pendingView?.isConnected) return;

        var filtering = !!(state.dashboard.dateFrom || state.dashboard.dateTo || state.dashboard.userId);

        // Account selector (managers only)
        var accountSelect = '';
        if (isManager) {
            var opts = '<option value="">Todas las cuentas</option>' +
                (state.dashboard.users || []).map(function(u) {
                    var lbl = u.full_name ? (u.full_name + ' (' + u.username + ')') : u.username;
                    return '<option value="' + u.id + '"' + (String(state.dashboard.userId) === String(u.id) ? ' selected' : '') + '>' + escapeHtml(lbl) + '</option>';
                }).join('');
            accountSelect = '<select id="dash-user" onchange="handleDashboardUser(this.value)" style="min-width:200px;">' + opts + '</select>';
        }

        var todayStr = appTodayStr();
        var filterBar =
            '<div class="card mb-4"><div class="card-body" style="display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;">' +
                '<div style="display:flex;flex-direction:column;gap:4px;">' +
                    '<label style="font-size:12px;font-weight:600;color:#64748B;">Desde</label>' +
                    '<input type="date" lang="es" id="dash-from" value="' + escapeHtml(state.dashboard.dateFrom) + '" max="' + todayStr + '" onchange="handleDashboardDate(\'from\', this.value)" style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;">' +
                '</div>' +
                '<div style="display:flex;flex-direction:column;gap:4px;">' +
                    '<label style="font-size:12px;font-weight:600;color:#64748B;">Hasta</label>' +
                    '<input type="date" lang="es" id="dash-to" value="' + escapeHtml(state.dashboard.dateTo) + '" max="' + todayStr + '" onchange="handleDashboardDate(\'to\', this.value)" style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;">' +
                '</div>' +
                (isManager ? '<div style="display:flex;flex-direction:column;gap:4px;"><label style="font-size:12px;font-weight:600;color:#64748B;">Cuenta</label>' + accountSelect + '</div>' : '') +
                '<div style="display:flex;gap:8px;">' +
                    '<button class="btn btn-secondary btn-sm" onclick="setDashboardToday()">Hoy</button>' +
                    '<button class="btn btn-ghost btn-sm" onclick="resetDashboardFilters()">Limpiar</button>' +
                '</div>' +
            '</div></div>';

        var sentLabel = filtering ? 'Aceptados (filtro)' : 'Aceptados Hoy';

        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Panel Principal</h1>' +
            filterBar +
            '<div class="stats-grid">' +
                '<div class="stat-card"><div class="stat-icon blue"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"></line><polygon points="22 2 15 22 11 13 2 9 22 2"></polygon></svg></div><div class="stat-label">' + sentLabel + '</div><div class="stat-value">' + stats.today_sent + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon green"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg></div><div class="stat-label">Tasa de Entrega</div><div class="stat-value">' + stats.success_rate + '%</div></div>' +
                '<div class="stat-card"><div class="stat-icon yellow"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg></div><div class="stat-label">En Proceso</div><div class="stat-value">' + stats.total_pending + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon red"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg></div><div class="stat-label">Rechazados</div><div class="stat-value">' + stats.total_failed + '</div></div>' +
            '</div>' +
            '<div class="stats-grid" style="grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));">' +
                '<div class="stat-card"><div class="stat-label">Total Contactos</div><div class="stat-value" style="font-size:22px;">' + stats.total_contacts + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Total Plantillas</div><div class="stat-value" style="font-size:22px;">' + stats.total_templates + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">' + (filtering ? 'Aceptados (filtro)' : 'Total Aceptados') + '</div><div class="stat-value" style="font-size:22px;">' + stats.total_sent + '</div></div>' +
            '</div>';

        // Provider reconciliation view (carrier-style accounting)
        var rc = stats.reconciliation || {};
        var syncBtn = state.user && state.user.role === 'admin'
            ? '<button class="btn btn-secondary btn-sm" id="dr-sync-btn" onclick="runDrSync(false)" title="Consultar estados pendientes recientes (ultimas 72h)">Sincronizar estados</button>' +
              '<button class="btn btn-warning btn-sm" id="dr-backfill-btn" onclick="confirmDrBackfill()" title="Reconciliar historico: consulta TODOS los envios pendientes, no solo las ultimas 72h">Reconciliar historico</button>' +
              '<button class="btn btn-ghost btn-sm" id="rebill-btn" onclick="confirmRebillHistory()" title="Recalcula los segmentos facturados de TODO el historico con la regla actual (latin/ASCII 160, CJK/acentos efectivos 70)">Recalcular facturacion</button>'
            : '';
        var cacheNote = '<span style="font-size:12px;color:#64748B;display:inline-flex;align-items:center;gap:6px;" title="Los paneles se actualizan automaticamente cada 15 minutos. Contactos y gestion siempre en tiempo real.">' +
            '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>' +
            (stats.cached ? 'Datos en cache (15 min)' : 'Datos actualizados ahora') +
            '</span>';
        var refreshBtn = '<button class="btn btn-ghost btn-sm" id="dash-refresh-btn" onclick="refreshDashboard()" title="Actualizar paneles ahora">Actualizar ahora</button>';
        var curTz = state.dashboard.reportTz || 'local';
        var tzSelect =
            '<label style="font-size:12px;font-weight:600;color:#64748B;display:flex;flex-direction:column;gap:4px;">Zona horaria del reporte' +
            '<select id="rc-tz" onchange="handleReportTz(this.value)" style="padding:6px 8px;border:1px solid var(--border);border-radius:8px;font-size:13px;">' +
                '<option value="local"' + (curTz === 'local' ? ' selected' : '') + '>Venezuela (UTC-4)</option>' +
                '<option value="carrier"' + (curTz === 'carrier' ? ' selected' : '') + '>Operador (UTC+8, como el Excel)</option>' +
                '<option value="utc"' + (curTz === 'utc' ? ' selected' : '') + '>UTC</option>' +
            '</select></label>';
        var reconHtml =
            '<div class="card mt-4"><div class="card-header" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">' +
                '<h2 style="margin:0;">Conciliacion con operador</h2>' +
                '<div style="display:flex;align-items:flex-end;gap:10px;flex-wrap:wrap;">' + cacheNote + tzSelect + refreshBtn + syncBtn + '</div>' +
            '</div><div class="card-body">' +
              '<p style="font-size:12px;color:#64748B;margin:0 0 14px;">Cuenta real con el proveedor (excluye envios simulados). El corte de dia usa la zona horaria seleccionada; el valor por defecto es Venezuela (UTC-4); para cuadrar con el Excel de Rileci elige "Operador (UTC+8)". "Aceptados" = recibidos por el operador; "Entregados" = confirmacion de entrega final; "En proceso" aun sin reporte; Se cobran los segmentos aceptados, los rechazos comerciales y los intentos con espera agotada tras el envío. Los errores de API no consumen saldo ni cupo.</p>' +
              '<div class="stats-grid" style="grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));">' +
                '<div class="stat-card"><div class="stat-label">Aceptados</div><div class="stat-value" style="font-size:22px;">' + (rc.submitted || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Entregados</div><div class="stat-value" style="font-size:22px;color:var(--success);">' + (rc.delivered || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">En proceso</div><div class="stat-value" style="font-size:22px;color:var(--warning);">' + (rc.in_flight || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Rechazados</div><div class="stat-value" style="font-size:22px;color:var(--danger);">' + (rc.rejected || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Intentos facturados</div><div class="stat-value">' + (rc.billable_attempts || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Sin evidencia de envio</div><div class="stat-value">' + (rc.unproven || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">SMS facturados (segmentos)</div><div class="stat-value" style="font-size:22px;">' + (rc.billing_parts || 0) + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Tasa de entrega</div><div class="stat-value" style="font-size:22px;">' + (rc.delivery_rate || 0) + '%</div></div>' +
              '</div>' +
              ((rc.simulated || 0) > 0 ? '<p style="font-size:12px;color:var(--warning);margin:12px 0 0;">' + rc.simulated + ' envio(s) simulados excluidos de esta conciliacion.</p>' : '') +
              (rc.error ? '<p style="font-size:12px;color:var(--danger);margin:12px 0 0;">No se pudo calcular la conciliacion: ' + escapeHtml(rc.error) + '</p>' : '') +
            '</div></div>';

        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Panel Principal</h1>' +
            filterBar +
            '<div class="stats-grid">' +
                '<div class="stat-card"><div class="stat-icon blue"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"></line><polygon points="22 2 15 22 11 13 2 9 22 2"></polygon></svg></div><div class="stat-label">' + sentLabel + '</div><div class="stat-value">' + stats.today_sent + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon green"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"></polyline></svg></div><div class="stat-label">Tasa de Entrega</div><div class="stat-value">' + stats.success_rate + '%</div></div>' +
                '<div class="stat-card"><div class="stat-icon yellow"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg></div><div class="stat-label">En Proceso</div><div class="stat-value">' + stats.total_pending + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon red"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg></div><div class="stat-label">Rechazados</div><div class="stat-value">' + stats.total_failed + '</div></div>' +
            '</div>' +
            '<div class="stats-grid" style="grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));">' +
                '<div class="stat-card"><div class="stat-label">Total Contactos</div><div class="stat-value" style="font-size:22px;">' + stats.total_contacts + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Total Plantillas</div><div class="stat-value" style="font-size:22px;">' + stats.total_templates + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">' + (filtering ? 'Aceptados (filtro)' : 'Total Aceptados') + '</div><div class="stat-value" style="font-size:22px;">' + stats.total_sent + '</div></div>' +
            '</div>' +
            reconHtml +
            '<div class="card mt-4"><div class="card-header"><h2>' + (filtering ? 'Envios en el Periodo' : 'Envios de los Ultimos 7 Dias') + '</h2></div><div class="chart-container"><div class="bar-chart" id="weekly-chart"></div></div></div>' +
            buildHourlyCard(stats.hourly, todayStr);
        var chartEl = document.getElementById('weekly-chart');
        var maxCount = Math.max.apply(null, stats.last_7_days.map(function(d) { return d.count; }).concat([1]));
        chartEl.innerHTML = stats.last_7_days.map(function(d) {
            var height = (d.count / maxCount) * 120;
            var dateLabel = d.date.substring(5);
            return '<div class="bar-wrapper"><div class="bar-value">' + d.count + '</div><div class="bar" style="height:' + Math.max(height, 4) + 'px;"></div><div class="bar-label">' + dateLabel + '</div></div>';
        }).join('');
    } catch (err) { if (!pendingView?.isConnected) return;
        container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
    }
}

// ----- Per-half-hour send line chart (48 points, one every 30min) -----
function reportTzLabel(tz) {
    tz = tz || 'local';
    if (tz === 'carrier') return 'Operador (UTC+8)';
    if (tz === 'utc') return 'UTC';
    return 'Venezuela (UTC-4)';
}

function buildHourlyCard(hourly, todayStr) {
    return '<div class="card mt-4"><div class="card-header" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">' +
        '<h2 style="margin:0;">Envios por Hora del Dia</h2>' +
        '<div style="display:flex;align-items:center;gap:8px;">' +
            '<input type="date" lang="es" id="hourly-date" value="' + escapeHtml((hourly && hourly.date) || '') + '" max="' + todayStr + '" onchange="handleHourlyDate(this.value)" style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;font-size:13px;">' +
            '<span style="font-size:11px;color:#64748B;">Aceptados por el operador, cada 30 min (' + escapeHtml(reportTzLabel(hourly && hourly.report_tz)) + ')</span>' +
        '</div></div><div class="chart-container">' + buildHourlySvg(hourly) + '</div></div>';
}

function buildHourlySvg(hourly) {
    if (!hourly || !hourly.slots || !hourly.slots.length) {
        return '<div class="empty-state"><p>Sin datos para esta fecha.</p></div>';
    }
    var slots = hourly.slots;
    var W = 860, H = 250, padL = 42, padR = 12, padT = 14, padB = 30;
    var plotW = W - padL - padR, plotH = H - padT - padB;
    var maxV = 1, has = false;
    slots.forEach(function(s) { maxV = Math.max(maxV, s.count || 0); if ((s.count || 0) > 0) has = true; });
    if (maxV < 4) maxV = 4; else maxV = Math.ceil(maxV / 5) * 5; // nice axis
    var n = slots.length; // 48
    function xAt(i) { return padL + (n <= 1 ? 0 : i * plotW / (n - 1)); }
    function yAt(v) { return padT + (1 - (v || 0) / maxV) * plotH; }
    var svg = '<svg data-ui viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;display:block;" role="img" aria-label="Envios por hora">';
    // horizontal gridlines + y labels (5 steps)
    var steps = 4;
    for (var g = 0; g <= steps; g++) {
        var gy = padT + (g / steps) * plotH;
        var gv = maxV - (g / steps) * maxV;
        svg += '<line x1="' + padL + '" y1="' + gy + '" x2="' + (W - padR) + '" y2="' + gy + '" stroke="#E2E8F0" stroke-width="1"/>';
        svg += '<text x="' + (padL - 6) + '" y="' + (gy + 4) + '" text-anchor="end" font-size="10" fill="#94A3B8">' + Math.round(gv) + '</text>';
    }
    // x labels: every 4 hours (00:00, 04:00, ... 20:00) + end
    for (var xi = 0; xi < n; xi += 8) {
        var xL = xAt(xi);
        svg += '<text x="' + xL + '" y="' + (H - 12) + '" text-anchor="middle" font-size="10" fill="#94A3B8">' + escapeHtml(slots[xi].slot) + '</text>';
    }
    svg += '<text x="' + (W - padR) + '" y="' + (H - 12) + '" text-anchor="middle" font-size="10" fill="#94A3B8">24:00</text>';
    if (!has) {
        svg += '<text x="' + (padL + plotW / 2) + '" y="' + (padT + plotH / 2) + '" text-anchor="middle" font-size="13" fill="#94A3B8">Sin envios aceptados en' + (hourly.date ? ' ' + escapeHtml(hourly.date) : '') + '</text></svg>';
        return svg;
    }
    // polyline
    var pts = [];
    for (var i = 0; i < n; i++) { pts.push(xAt(i).toFixed(1) + ',' + yAt(slots[i].count).toFixed(1)); }
    svg += '<polyline points="' + pts.join(' ') + '" fill="none" stroke="#2563EB" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
    // area gradient fill
    var gradId = 'hg-dash';
    svg += '<defs><linearGradient id="' + gradId + '" x1="0" y1="0" x2="0" y2="1">' +
        '<stop offset="0%" stop-color="#2563EB" stop-opacity="0.16"/>' +
        '<stop offset="100%" stop-color="#2563EB" stop-opacity="0.01"/>' +
        '</linearGradient></defs>' +
        '<polygon points="' + padL + ',' + (padT + plotH) + ' ' + pts.join(' ') + ' ' + xAt(n - 1).toFixed(1) + ',' + (padT + plotH) + '" fill="url(#' + gradId + ')"/>';
    // points (only non-zero for clarity)
    for (var p = 0; p < n; p++) {
        if (!(slots[p].count > 0)) continue;
        var px = xAt(p), py = yAt(slots[p].count);
        svg += '<circle cx="' + px.toFixed(1) + '" cy="' + py.toFixed(1) + '" r="3" fill="#2563EB">' +
            '<title>' + escapeHtml(slots[p].slot) + ': ' + slots[p].count + ' envios</title></circle>';
    }
    svg += '</svg>';
    return svg;
}

function handleHourlyDate(value) {
    state.dashboard.hourlyDate = value || '';
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

// Auto-applied date filters must remain editable when moving the range
// beyond its previous boundary. Move the opposite end to the chosen day.
function changeReportDay(range, start, value) {
    range[start ? 'dateFrom' : 'dateTo'] = value;
    if (range.dateFrom && range.dateTo && range.dateFrom > range.dateTo) {
        range[start ? 'dateTo' : 'dateFrom'] = value;
        return true;
    }
    return false;
}

function handleDashboardDate(which, value) {
    changeReportDay(state.dashboard, which === 'from', value);
    state.dashboard.hourlyDate = '';
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

function handleDashboardUser(value) {
    state.dashboard.userId = value;
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

function setDashboardToday() {
    var t = appTodayStr();
    state.dashboard.dateFrom = t;
    state.dashboard.dateTo = t;
    state.dashboard.hourlyDate = t;
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

function resetDashboardFilters() {
    state.dashboard.dateFrom = '';
    state.dashboard.dateTo = '';
    state.dashboard.userId = '';
    state.dashboard.hourlyDate = '';
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

async function runDrSync(backfill) {
    var btn = document.getElementById('dr-sync-btn');
    var label = btn && btn.textContent;
    if (btn) { btn.disabled = true; btn.textContent = 'Sincronizando...'; }
    try {
        var body = {};
        if (backfill) body = { backfill: true, max_records: 20000 };
        var res = await api('/api/sms/dr-sync', { method: 'POST', body: body });
        var msg = 'Sincronizacion: ' + (res.checked || 0) + ' consultados, ' +
            (res.delivered || 0) + ' entregados, ' + (res.failed || 0) + ' fallidos';
        if (res.skipped) msg = 'Otro proceso esta sincronizando, reintentare pronto.';
        else if (res.pending != null) msg += ' (quedan ' + res.pending + ' en cola)';
        showToast(msg, res.skipped ? 'info' : 'success');
    } catch (err) {
        showToast('Error al sincronizar: ' + err.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = label; }
        var content = document.getElementById('page-content');
        if (content && state.currentPage === 'dashboard') renderDashboard(content, { forceRefresh: true });
    }
}

async function confirmDrBackfill() {
    if (!panelConfirm('Reconciliar TODO el historico?\n\nConsultara al operador el estado final de todos los envios pendientes (no solo las ultimas 72h) para corregir la conciliacion en el panel. Si hay una gran cantidad, se procesan lotes de 20.000 por clic; vuelve a pulsar el boton para continuar hasta vaciar la cola.')) return;
    await runDrSync(true);
}

async function confirmRebillHistory() {
    if (!panelConfirm('Recalcular la facturacion de TODO el historico?\n\nSe volveran a contar los segmentos de cada SMS con la regla actual: el texto efectivamente enviado (ya normalizado) se clasifica a 160 caracteres si es ASCII/Latin, o 70 si conserva caracteres CJK. Los SMS que antes se habian facturado a 70 por acentos en el original (que se quitan al enviarse) se reduciran a 160. El proceso recorre la tabla en lotes y puede tardar; los paneles se actualizan al terminar.')) return;
    await runRebillHistory();
}

async function runRebillHistory() {
    var btn = document.getElementById('rebill-btn');
    var lastId = 0;
    var totalChanged = 0;
    var totalRows = 0;
    var batchDelta = 0;
    var rounds = 0;
    if (btn) { btn.disabled = true; }
    try {
        while (true) {
            rounds += 1;
            if (btn) btn.textContent = 'Recalculando... (' + (totalRows || 0) + ')';
            var res = await api('/api/sms/recompute-billing', {
                method: 'POST',
                body: JSON.stringify({ max_records: 50000, last_id: lastId })
            });
            if (res.error) throw new Error(res.error);
            lastId = res.next_last_id || lastId;
            totalChanged += (res.changed || 0);
            totalRows = res.total_rows || totalRows;
            batchDelta += (res.segments_delta_in_batch || 0);
            if (res.done) break;
            if (rounds >= 500) break; // safety guard against an endless loop
        }
        showToast('Facturacion recalculada: ' + totalChanged + ' de ' + totalRows +
            ' registros ajustados (' + (batchDelta <= 0 ? batchDelta : '+' + batchDelta) +
            ' segmentos). Paneles actualizados.', 'success');
        var dashContent = document.getElementById('page-content');
        if (dashContent && state.currentPage === 'dashboard') await renderDashboard(dashContent, { forceRefresh: true });
    } catch (e) {
        showToast('Error al recalcular facturacion: ' + e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.textContent = 'Recalcular facturacion'; }
    }
}

async function refreshDashboard() {
    var btn = document.getElementById('dash-refresh-btn');
    if (btn) { btn.disabled = true; btn.textContent = 'Actualizando...'; }
    var content = document.getElementById('page-content');
    if (content) await renderDashboard(content, { forceRefresh: true });
}

function handleReportTz(value) {
    state.dashboard.reportTz = value;
    var content = document.getElementById('page-content');
    if (content) renderDashboard(content);
}

// Direct card actions may enter contacts before the first contacts navigation.
let usersPage;
const pageLoaders = {
    sms: () => import('./pages/sms.js'),
    records: () => import('./pages/records.js'),
    voice: () => import('./pages/voice.js'),
    extensions: () => import('./pages/extensions.js'),
    email: () => import('./pages/email.js'),
    users: () => import('./pages/users.js'),
    contacts: () => import('./pages/contacts.js'),
    groups: () => import('./pages/groups.js')
};
const loadedPages = new Map();

function pageDependencies(name) {
    if (name === 'records') return {
        changeReportDay, copySmsContent, downloadRecordsCsv, formatFullDate, getStatusBadge,
        loadRecordsFilters, loadingHtml, recordsExportButton, recordsPagination, renderAccessDenied,
        validRecordsSelection
    };
    if (name === 'sms') return {
        applyQuotaUI, hideModal, loadingHtml, panelConfirm, refreshConfigPage, refreshMyQuota,
        showModal, showToast, variableChips, WorkWatch
    };
    if (name === 'voice') return {
        loadingHtml, showToast, panelConfirm, refreshConfigPage, VOICE_COUNTRY_LABELS, navigateTo, watchReport
    };
    if (name === 'extensions') return { panelConfirm, showToast, watchReport };
    if (name === 'email') return {
        loadingHtml, showToast, panelConfirm, refreshMyQuota, applyQuotaUI, quotaExceeded,
        normalizePaymentLink, variableChips, renderPagination, recordsPagination,
        loadRecordsFilters, validRecordsSelection, recordsExportButton, changeReportDay,
        formatDuration, refreshEmailConfigPage, renderAccessDenied, SMS_PRICING_COUNTRIES,
        setSendersMode() { _configPageMode = 'email-senders'; }
    };
    if (name === 'users') return {
        loadingHtml, showModal, hideModal, showToast, panelConfirm,
        ROLE_LABELS, ROLE_BADGE, StaffUI: window.StaffUI, retentionLabel, renderOperations
    };
    return {
        loadingHtml, showModal, hideModal, showToast, panelConfirm,
        renderPagination, lastCallCell, formatDuration, formatShortDate,
        normalizePaymentLink, applyMobileTableLabels, toEsDateInput
    };
}

function loadPage(name) {
    if (!loadedPages.has(name)) {
        loadedPages.set(name, pageLoaders[name]().then(module => {
            const page = module.createPage(pageDependencies(name));
            // Inline form submissions need synchronous preventDefault handlers.
            if (name === 'users') usersPage = page;
            Object.assign(window, page.handlers);
            return page;
        }).catch(error => {
            loadedPages.delete(name);
            throw error;
        }));
    }
    return loadedPages.get(name);
}

async function pageAction(name, action, args, container, host) {
    const viewer = state.user;
    const view = host || container || document.getElementById('page-content');
    if (container && !loadedPages.has(name)) container.innerHTML = loadingHtml();
    try {
        const page = await loadPage(name);
        if (viewer !== state.user || !view?.isConnected) return;
        return await page[action](...args);
    } catch (error) {
        if (viewer !== state.user || !view?.isConnected) return;
        const message = smsText('Página no disponible. Vuelva a intentarlo.', '页面暂时不可用，请重试。');
        if (container) container.textContent = message;
        else showToast(message, 'error');
        console.error('Page action failed', name, error);
    }
}

function recordsView(action) {
    const content = document.getElementById('page-content');
    return pageAction('records', action, [content], content);
}

// Entry points available before any SMS navigation. The cached page owns
// both the web sheet and embedded panel, including their single send lock.
function openQuickSms(...args) { return pageAction('sms', 'openQuickSms', args); }
function reviewSms(...args) { return pageAction('sms', 'reviewSms', args); }
function showBatchImportModal(...args) { return pageAction('sms', 'showBatchImportModal', args); }
function renderQuickSendEmbed() { return pageAction('sms', 'renderQuickSendEmbed', [], null, document.body); }
function renderEmbedLogin() { return pageAction('sms', 'renderEmbedLogin', [], null, document.body); }

function emailView(action, container, options) {
    if (container) return pageAction('email', action, [container, options], container);
}
function renderUsers(container, resetFilters = false) {
    return pageAction('users', 'renderUsers', [container, resetFilters], container);
}
function renderContacts(container) {
    return pageAction('contacts', 'renderContacts', [container], container);
}
function renderGroups(container) {
    return pageAction('groups', 'renderGroups', [container], container);
}
function showEditContactModal(...args) {
    return pageAction('contacts', 'showEditContactModal', args);
}
function deleteContact(...args) {
    return pageAction('contacts', 'deleteContact', args);
}

// ============================================================
// Infinity rings the assigned extension before connecting the contact.
// ============================================================
async function dialZoiper(phone, name) {
    var num = String(phone || '').replace(/[^\d+]/g, '');
    if (!num) { showToast('Numero invalido', 'error'); return; }
    var label = name ? name + ' (' + num + ')' : num;
    showToast('Iniciando llamada...', 'info');
    try {
        var contactNames = {};
        if (name) { contactNames[num] = name; }
        var res = await api('/api/voice/call', {
            method: 'POST',
            body: JSON.stringify({ phones: [num], contact_names: contactNames,
                expected_country: state.user.role !== 'admin' ? state.user.voice_country : undefined })
        });
        var r = (res && res.results && res.results[0]) || {};
        if (r.status !== 'initiated' || r.error) {
            showToast(r.error || 'No se pudo iniciar la llamada', 'error');
            return;
        }
        showToast('Llamando a tu Zoiper: responde para conectar con ' + label, 'success');
    } catch (e) {
        var msg = String((e && e.message) || '');
        if (msg.indexOf('extension') !== -1 || msg.indexOf('Extensi') !== -1) {
            showToast('Sin extension asignada. Pide al administrador tu extension.', 'error');
        } else {
            showToast(msg || 'Error al iniciar la llamada', 'error');
        }
    }
}

function recordsExportButton(channel, query) {
    const filters = new URLSearchParams(query);
    filters.delete('page');
    filters.delete('per_page');
    const url = '/api/' + channel + '/records/export?' + filters;
    return '<button class="btn btn-primary btn-sm" data-csv="' + escapeHtml(url) +
        '" onclick="downloadRecordsCsv(this,this.dataset.csv)">Exportar CSV</button>';
}

async function downloadRecordsCsv(btn, path) {
    const defaultHtml = btn ? btn.innerHTML : '';
    try {
        if (btn) { btn.disabled = true; btn.style.opacity = '0.6'; btn.style.cursor = 'wait'; }
        const response = await fetch(path, { credentials: 'include' });
        if (!response.ok) {
            const data = await response.json().catch(() => ({}));
            throw new Error(data.error || 'Error al exportar');
        }
        const total = parseInt(response.headers.get('X-Total-Rows') || '0', 10);
        const exported = parseInt(response.headers.get('X-Exported-Rows') || '0', 10);
        const truncated = response.headers.get('X-Export-Truncated') === '1';
        const blob = await response.blob();
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        const prefix = path.startsWith('/api/activity') ? 'actividad' :
            (path.startsWith('/api/email/') ? 'registros_correo' : 'registros_sms');
        a.download = prefix + '_' + todayLocalStr() + '.csv';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        window.URL.revokeObjectURL(url);
        showToast(truncated
            ? 'Exportados ' + exported + ' de ' + total + ' registros (limite). Afina los filtros para el resto.'
            : 'Exportacion completada (' + exported + ' registros)', 'success');
    } catch (err) {
        showToast(err.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.style.opacity = ''; btn.style.cursor = ''; btn.innerHTML = defaultHtml; }
    }
}

// ============================================================
// Content Search
// ============================================================
if (!state.contentSearch) state.contentSearch = withToday({ keyword: '', page: 1, perPage: 20, total: 0, totalPages: 0, team: '', sender: '' });
function loadRecordsFilters(team) {
    return api('/api/records/filters' + (team ? '?team=' + encodeURIComponent(team) : ''));
}

function validRecordsSelection(filters, team, sender) {
    return (!team || filters.teams.some(t => String(t.id) === String(team))) &&
           (!sender || filters.accounts.some(a => String(a.id) === String(sender)));
}

// ============================================================
// Users (Admin + Team Admin)
// ============================================================
var ROLE_LABELS = { admin: 'Administrador del Sistema', team_admin: 'Administrador de Equipo', team_member: 'Miembro de Equipo' };
var ROLE_BADGE = { admin: 'badge-blue', team_admin: 'badge-green', team_member: 'badge-gray' };
// Permission menu items definition
var PERM_ITEMS = [
    { key: 'agent-report', label: 'Resumen de agentes', icon: 'grid' },
    { key: 'dashboard', label: 'Panel Principal', icon: 'grid' },
    { key: 'contacts', label: 'Contactos', icon: 'users' },
    { key: 'groups', label: 'Grupos', icon: 'folder' },
    { key: 'templates', label: 'Plantillas', icon: 'file' },
    { key: 'send', label: 'Enviar SMS', icon: 'send' },
    { key: 'records', label: 'Registros SMS', icon: 'activity' },
    { key: 'email-records', label: 'Registros de Correo', icon: 'mail' },
    { key: 'email-records-team', label: 'Correos del Equipo', icon: 'mail' },
    { key: 'email-replies', label: 'Respuestas de Correo', icon: 'mail' },
    { key: 'content-search', label: 'Buscar Contenido', icon: 'search' },
    { key: 'users', label: 'Usuarios', icon: 'user-plus' },
    { key: 'my-account', label: 'Mi Cuenta', icon: 'user' },
    { key: 'my-team', label: 'Mi Equipo', icon: 'users' },
    { key: 'all-teams', label: 'Todos los Equipos', icon: 'bar-chart' },
    { key: 'api-config', label: 'Configuracion de APIs', icon: 'settings', adminOnly: true },
    { key: 'email-senders', label: 'Direcciones envio por APP', icon: 'mail' },
    { key: 'extensions', label: 'Extensiones', icon: 'phone', adminOnly: true },
    { key: 'retention', label: 'Retencion de Contactos', icon: 'shield' },
    { key: 'team-api-select', label: 'Seleccionar API de Equipo', icon: 'server', adminOnly: true }
];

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

        if (window.MobileNative && MobileNative.getFloatingPlugin && MobileNative.getFloatingPlugin()) {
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
        if (window.MobileNative && MobileNative.getFloatingPlugin && MobileNative.getFloatingPlugin()) refreshBubbleToggle();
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

let settlementRequest = 0;
async function renderSettlement(container) {
    const requestId = ++settlementRequest;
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
        if (requestId !== settlementRequest || !container.isConnected) return;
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
        if (requestId === settlementRequest) container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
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
    if (state.user.role !== 'admin') {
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
        if (state.workQuality.team) params.set('team', state.workQuality.team);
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
            '<select onchange="state.workQuality.team=this.value;renderWorkQuality(document.getElementById(\'page-content\'))">' + teamOpts + '</select>' +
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

// ============================================================
// Config (Admin)
// ============================================================
async function renderTeamApiConfig(container) {
    if (state.user.role !== 'admin') { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
    container.innerHTML = loadingHtml();
    try {
        var data = await api('/api/config/team-api-config');
        var teams = data.teams || [];
        var globalEmailLimit = data.global_daily_email_limit || 0;

        var teamRows = teams.map(function(t) {
            var apiCell;
            if (t.configured) {
                apiCell = '<span class="badge badge-success">' + escapeHtml(t.api_config_name) + ' (' + escapeHtml(t.api_config_country) + ')</span>';
            } else {
                apiCell = '<span class="badge badge-danger">No configurado</span><br><small class="text-secondary">Contacta al Administrador del Sistema (pais ' + escapeHtml(t.admin_country || '-') + ')</small>';
            }
            return '<tr>' +
                '<td><strong>' + escapeHtml(t.team_admin_name) + '</strong><br><small class="text-secondary">' + escapeHtml(t.team_admin_full_name || '') + '</small></td>' +
                '<td style="text-align:center;"><span class="badge badge-info">' + escapeHtml(t.admin_country || 'Global') + '</span></td>' +
                '<td>' + apiCell + '</td>' +
                '<td style="text-align:center;"><input type="number" min="0" max="100000" value="' + (t.daily_email_limit || 0) + '" id="team-email-limit-' + t.team_admin_id + '" style="width:80px;padding:6px 8px;border:1px solid #E2E8F0;border-radius:8px;font-size:13px;text-align:center;"></td>' +
                '<td style="text-align:center;"><button class="btn btn-primary btn-sm" onclick="saveTeamLimit(' + t.team_admin_id + ')">Guardar</button></td>' +
                '</tr>';
        }).join('');

        var html = '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">API y Limites por Equipo</h1></div>' +
            '<div class="card mb-4"><div class="card-header"><h3 style="margin:0;">Nota</h3></div><div class="card-body">' +
            '<p class="text-secondary" style="margin-bottom:0;">' + smsText('Cada empleado usa su canal SMS y su extensión. Sin canal asignado no puede enviar SMS.', '员工按本人绑定的短信通道发短信，按本人绑定的分机拨号。未绑定短信通道时无法发送。') + '</p>' +
            '</div></div>' +
            '<div class="card mb-4"><div class="card-header"><h3 style="margin:0;">Límite diario global de correo</h3></div><div class="card-body">' +
            '<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">' +
            '<input type="number" id="global-email-daily-limit" min="0" max="100000" value="' + globalEmailLimit + '" style="width:140px;padding:8px 10px;border:1px solid #E2E8F0;border-radius:8px;font-size:14px;text-align:center;">' +
            '<span class="text-secondary">Correos por miembro / dia (0 = sin limite)</span>' +
            '<button class="btn btn-primary" onclick="saveGlobalEmailLimit()">Guardar correos global</button>' +
            '</div></div></div>' +
            '<div class="card"><div class="card-header"><h3 style="margin:0;">Configuracion por equipo</h3></div><div class="card-body">' +
            '<p class="text-secondary mb-3">Los límites SMS se configuran en Usuarios → Permisos del administrador de equipo → Servicios.</p>' +
            (teams.length > 0 ? '<div class="table-container"><table><thead><tr><th>Equipo (Admin)</th><th style="text-align:center;">Pais</th><th>API asignada (automatica)</th><th style="text-align:center;">Limite correos<br><small>por miembro / dia</small></th><th style="text-align:center;"></th></tr></thead><tbody>' + teamRows + '</tbody></table></div>' : '<div class="empty-state"><p>No hay equipos configurados</p></div>') +
            '</div></div>';

        container.innerHTML = html;
    } catch (err) { container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
}

async function saveTeamLimit(teamAdminId) {
    var emailEl = document.getElementById('team-email-limit-' + teamAdminId);
    if (!emailEl) return;
    var emailVal = parseInt(emailEl.value, 10);
    if (isNaN(emailVal) || emailVal < 0) {
        showToast('Introduce numeros validos (0 = sin limite)', 'error'); return;
    }
    try {
        await api('/api/config/team-api-config', { method: 'PUT', body: { team_admin_id: teamAdminId, daily_email_limit: emailVal } });
        showToast('Límite de correo guardado', 'success');
    } catch (err) { showToast(err.message, 'error'); }
}

async function saveGlobalEmailLimit() {
    var el = document.getElementById('global-email-daily-limit');
    if (!el) return;
    var val = parseInt(el.value, 10);
    if (isNaN(val) || val < 0) { showToast('Introduce un numero valido (0 = sin limite)', 'error'); return; }
    try {
        await api('/api/config/daily-limit', { method: 'POST', body: { limit: val, type: 'email' } });
        showToast('Limite global de correos guardado', 'success');
    } catch (err) { showToast(err.message, 'error'); }
}

function menuRestriction(role, id) {
    if (role === 'group-lead') return ['agent-report','voice-cdr'].includes(id)
        ? 'Según asignación' : smsText('Sin acceso', '无访问权限');
    if (role === 'admin') return '';
    if (id === 'agent-report') return role === 'data_agent' ? 'Según asignación' : role === 'team_admin' ? '' : 'Solo gestión';
    if (role === 'data_agent') return ['records','email-records','voice-cdr','voice-cdr-stats','extension-stats'].includes(id) ? 'Según asignación' : 'Solo informe';
    if (role === 'team_admin' && id === 'settlement') return 'Requiere permiso';
    if (['settlement','work-quality','activity','role-permissions','api-config','extensions',
         'team-api-select','email-pricing','all-teams'].includes(id)) return 'Solo admin';
    if (role === 'team_member' && ['my-team','email-records-team'].includes(id)) return 'Solo equipo';
    if (role !== 'team_admin' && ['users','retention','email-senders'].includes(id)) return 'Solo gestión';
    return '';
}

function applyRoleSidebar(role, menu, perms, teamSettlement=false, agentVoice=false, blocked=[]) {
    document.querySelectorAll('.sidebar-nav [data-page]').forEach(el => {
        const id = el.dataset.page;
        if (role==='data_agent') {
            const visible = id==='agent-report' ? perms.includes(id) : id==='voice-cdr' && agentVoice;
            el.style.display = visible ? 'flex' : 'none';
            if (visible) {
                el.setAttribute('href','#/'+id);
                el.removeAttribute('aria-disabled');
                el.removeAttribute('title');
            } else el.removeAttribute('href');
            return;
        }
        const granted = id==='settlement' && role==='team_admin' && teamSettlement;
        let visible = Array.isArray(menu) ? menu.includes(id) : role === 'admin' ||
            perms.includes(id) || ['voice-cdr','voice-cdr-stats','voice-monitor'].includes(id);
        if (role === 'team_admin' && id === 'settlement') visible = granted;
        if (role === 'team_admin' && id === 'agent-report') visible = perms.includes(id);
        if (role !== 'admin' && (blocked.includes(id) ||
            (['groups','email-records-team'].includes(id) && !perms.includes(id)))) visible = false;
        el.style.display = visible ? 'flex' : 'none';
        const reason = granted ? '' : menuRestriction(role,id);
        if (!visible || reason) {
            el.removeAttribute('href');
            el.setAttribute('aria-disabled','true');
            el.title = reason;
        } else {
            el.setAttribute('href','#/'+id);
            el.removeAttribute('aria-disabled');
            el.removeAttribute('title');
        }
    });
}

// app.js runs after the sidebar markup and before deferred localization.
// Keep original labels for both the role editor and the new-role dialog.
const roleMenuCatalog = Array.from(document.querySelectorAll('.sidebar-nav [data-page]'), el =>
    ({id: el.dataset.page, label: el.querySelector('span')?.textContent || el.dataset.page}));

async function renderRolePermissions(container, selectedRole) {
    if (state.user.role !== 'admin') return renderAccessDenied(container);
    container.innerHTML = loadingHtml();
    try {
        const data = await api('/api/role-permissions');
        const roles = data.roles;
        if (!container.isConnected) return;
        const heading = role => escapeHtml(role.role === 'group-lead'
            ? smsText('Líder de grupo','组长') : role.role_label || role.role);
        container.innerHTML = `<section class="role-center">
            <div class="flex-between"><h1>Permisos por Rol</h1>
                <button class="btn btn-primary" id="role-create">+ Crear rol</button></div>
            <p class="text-secondary">Define el menú de cada rol. Los permisos individuales tienen prioridad.</p>
            <div class="role-switch" aria-label="Seleccionar rol">${roles.map(r =>
                '<button type="button" aria-pressed="false">'+heading(r)+'</button>').join('')}</div>
            <div class="card">
                <div class="card-header flex-between"><h2></h2><span class="badge badge-blue"></span></div>
                <div class="card-body">
                    <p class="role-help"></p><div class="role-groups"></div>
                    <div class="role-actions">
                        <button class="btn btn-ghost" id="role-delete">Eliminar rol</button>
                        <button class="btn btn-secondary" id="role-reset">Deshacer cambios</button>
                        <button class="btn btn-primary" id="role-save">Guardar cambios</button>
                    </div>
                </div>
            </div>
            <div class="role-note"><span>Configura telefonía, SMS por país, límites y acceso a datos por usuario.</span>
                <a href="#/users">Usuarios → Permisos</a></div>
        </section>`;
        const find = selector => container.querySelector(selector);
        const tabs = [...container.querySelectorAll('.role-switch button')];
        const save = find('#role-save'), reset = find('#role-reset'), remove = find('#role-delete');
        const drafts = roles.map(r => new Set(r.menu));
        const sections = [
            ['Inicio y contactos', ['dashboard','contacts','groups','templates','content-search','retention']],
            ['SMS y correo', ['send','records','email','email-records','email-records-team','email-replies','email-senders']],
            ['Voz', ['voice-cdr','voice-cdr-stats','extension-stats','voice-monitor','extensions']],
            ['Equipo y cuenta', ['users','my-account','my-team','all-teams','agent-report']],
            ['Administración', []]
        ];
        function show(i) {
            const r = roles[i], pages = roleMenuCatalog;
            tabs.forEach((button,k) => button.setAttribute('aria-pressed',String(k===i)));
            find('.role-center h2').textContent = tabs[i].textContent;
            find('.role-help').textContent = r.role === 'admin'
                ? 'Ocultar páginas conserva el acceso de administrador. Para volver, usa #/role-permissions.'
                : r.role === 'group-lead' ? smsText(
                    'Solo el resumen y las llamadas están disponibles para los miembros asignados. El restablecimiento de contraseñas requiere acceso al resumen. Los demás menús no conceden acceso.',
                    '组长仅可查看已分配员工的综合报表和话单。重置员工密码需要开启综合报表。勾选其他菜单不会授予访问权限。')
                : r.role === 'data_agent' ? 'Este perfil usa el resumen de agentes y, con permiso de voz, el registro de llamadas. Los permisos se administran en Usuarios → Datos.'
                : 'Los enlaces restringidos se muestran bloqueados. Cada usuario conserva su ámbito de datos.';
            remove.hidden = r.role === 'data_agent' || r.is_builtin;
            const groups = find('.role-groups');
            groups.replaceChildren();
            function update() {
                const n = drafts[i].size;
                find('.role-center .badge').textContent = n + ' de ' + pages.length + ' seleccionados';
                const dirty = drafts[i].size !== r.menu.length || r.menu.some(k => !drafts[i].has(k));
                reset.disabled = save.disabled = !dirty;
                tabs[i].classList.toggle('dirty',dirty);
            }
            for (const [name,ids] of sections) {
                const entries = pages.filter(p => ids.length ? ids.includes(p.id) : !sections.some(s => s[1].includes(p.id)));
                if (!entries.length) continue;
                const block = document.createElement('section');
                block.innerHTML = '<h3>'+name+'</h3><div class="role-grid"></div>';
                entries.forEach(p => {
                    const label = document.createElement('label');
                    const reason = menuRestriction(r.role,p.id);
                    label.innerHTML = '<input type="checkbox"><span>'+escapeHtml(p.label)+'</span>' +
                        (reason ? '<small>'+reason+'</small>' : '');
                    const check = label.firstChild;
                    check.value = p.id;
                    check.checked = drafts[i].has(p.id);
                    check.onchange = () => {
                        if (check.checked) drafts[i].add(p.id);
                        else drafts[i].delete(p.id);
                        update();
                    };
                    block.lastChild.append(label);
                });
                groups.append(block);
            }
            reset.onclick = () => { drafts[i] = new Set(r.menu); show(i); };
            remove.onclick = () => deleteRole(r.role);
            save.onclick = async () => {
                const menu = roleMenuCatalog.filter(p => drafts[i].has(p.id)).map(p => p.id);
                save.disabled = true;
                try {
                    const result = await api('/api/role-permissions/' + encodeURIComponent(r.role),
                        {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({menu})});
                    r.menu = result.menu;
                    if (r.role === state.user.role) {
                        state.user.sidebar = r.menu;
                        applyRoleSidebar(r.role,r.menu,state.user.permissions);
                    }
                    showToast('Menú guardado · ' + tabs[i].textContent);
                } catch (err) { showToast(err.message,'error'); }
                if (tabs[i].getAttribute('aria-pressed') === 'true') update();
                else tabs[i].classList.toggle('dirty',drafts[i].size !== r.menu.length || r.menu.some(k => !drafts[i].has(k)));
            };
            update();
        }
        tabs.forEach((button,i) => button.onclick = () => show(i));
        find('#role-create').onclick = showCreateRoleModal;
        show(Math.max(0,roles.findIndex(r => r.role === selectedRole)));
    } catch (err) { container.innerHTML = '<div class="empty-state">'+escapeHtml(err.message)+'</div>'; }
}

function showCreateRoleModal() {
    var checkboxes = roleMenuCatalog.map(function(item) {
        const reason = menuRestriction('', item.id);
        return '<label style="display:flex;align-items:center;gap:8px;padding:8px 0;cursor:pointer;border-bottom:1px solid var(--border);"><input type="checkbox" class="new-role-perm" value="' + item.id + '" style="width:16px;height:16px;accent-color:var(--primary);"><span style="font-size:14px;">' + escapeHtml(item.label) + '</span>' +
            (reason ? '<small>'+reason+'</small>' : '') + '</label>';
    }).join('');
    showModal('Crear Rol', '<form onsubmit="createRole(event)"><div class="form-group"><label>Identifador del rol</label><input type="text" name="role" required placeholder="ej. data_specialist" pattern="[a-z0-9_]+" title="Solo minusculas, numeros y guiones bajos"><small class="text-secondary">Clave unica del rol (minusculas, sin espacios).</small></div><div class="form-group"><label>Nombre del rol</label><input type="text" name="label" required placeholder="ej. Analista de Datos"><small class="text-secondary">Nombre que se muestra en la lista de usuarios.</small></div><div class="form-group"><label style="font-weight:600;">Permisos</label><div style="max-height:260px;overflow-y:auto;border:1px solid var(--border);border-radius:8px;padding:0 12px;">' + checkboxes + '</div><small class="text-secondary">Los enlaces restringidos serán visibles pero estarán bloqueados.</small></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Crear Rol</button></div></form>');
}

async function createRole(e) {
    e.preventDefault();
    var form = e.target;
    var role = form.role.value.trim();
    var label = form.label.value.trim();
    var permissions = [];
    form.querySelectorAll('.new-role-perm:checked').forEach(function(cb) { permissions.push(cb.value); });
    try {
        await api('/api/role-permissions', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({role: role, label: label, menu: permissions}) });
        usersPage?.invalidateRoles();
        hideModal(); showToast('Rol creado', 'success');
        if (state.currentPage === 'role-permissions') renderRolePermissions(document.getElementById('page-content'), role);
    } catch (err) { showToast('Error: ' + err.message, 'error'); }
}

async function deleteRole(role) {
    if (!panelConfirm('Esta seguro de eliminar el rol "' + role + '"?')) return;
    try {
        await api('/api/role-permissions/' + role, { method: 'DELETE' });
        usersPage?.invalidateRoles();
        showToast('Rol eliminado', 'success');
        if (state.currentPage === 'role-permissions') renderRolePermissions(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
}

// ============================================================
// API Config pages (SMS / Voz / Correo)
// A unified page merges SMS+Voz per country and Email separately.
// refreshConfigPage / refreshEmailConfigPage re-render whichever
// page is currently active so standalone pages still work.
// ============================================================
var _configPageMode = 'sms'; // 'sms' | 'unified'
function refreshConfigPage() {
    var content = document.getElementById('page-content');
    if (_configPageMode === 'unified') { renderUnifiedConfig(content); return; }
    if (state.user.role === 'team_admin') { renderAccessDenied(content); return; }
    pageAction('sms', 'renderConfig', [content], content);
}
function refreshEmailConfigPage() {
    var content = document.getElementById('page-content');
    if (_configPageMode === 'unified') { renderUnifiedConfig(content); return; }
    if (_configPageMode === 'email-senders') { emailView('renderEmailSendersPage', content); return; }
    emailView('renderEmailConfig', content);
}

async function syncSystemBubble() {
    if (!window.MobileNative || !MobileNative.getFloatingPlugin) return;
    try {
        if (await MobileNative.isBubbleRunning()) return;
        if (await MobileNative.canDrawOverlays()) {
            await MobileNative.startBubble(window.location.origin);
        }
    } catch (e) {}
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

// Bind once DOM ready
document.addEventListener('DOMContentLoaded', () => {
    // If the native system bubble is running, hide the in-app FAB to avoid duplicates.
    if (window.MobileNative && typeof MobileNative.syncInAppFab === 'function') {
        setTimeout(() => MobileNative.syncInAppFab(), 600);
    }
});

function formatDuration(sec) {
    sec = parseInt(sec || 0, 10);
    if (!sec) return '-';
    var m = Math.floor(sec / 60), s = sec % 60;
    return (m > 0 ? m + 'm ' : '') + s + 's';
}

function formatShortDate(v) {
    if (!v) return '';
    var d = parseAppDate(v);
    if (!d) return String(v).slice(0, 10);
    try {
        var dd = new Intl.DateTimeFormat('es-ES', { day: '2-digit', timeZone: APP_TZ }).format(d);
        var mm = new Intl.DateTimeFormat('es-ES', { month: '2-digit', timeZone: APP_TZ }).format(d);
        return dd + '/' + mm;
    } catch (e) {
        var s = String(v).slice(0, 10); return s;
    }
}

function formatShortDateTime(v) {
    if (!v) return '';
    var d = parseAppDate(v);
    if (!d) return String(v).slice(0, 16);
    try {
        return new Intl.DateTimeFormat('es-ES', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: APP_TZ }).format(d);
    } catch (e) {
        return String(v).slice(0, 16);
    }
}

function formatFullDate(v) {
    if (!v) return '-';
    var d = parseAppDate(v);
    if (!d) return String(v);
    try {
        return new Intl.DateTimeFormat('es-ES', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', timeZone: APP_TZ }).format(d);
    } catch (e) {
        return String(v);
    }
}

function toEsDateInput(v) {
    // Convierte 'YYYY-MM-DD HH:MM:SS' (almacenado, hora local de negocio) a
    // formato espanol DD/MM/AAAA HH:MM. Sin conversion de zona horaria: el valor
    // se guarda tal cual (America/Caracas) y debe volver igual al formulario.
    // Si solo se guardo la fecha (hora por defecto 23:59:59), muestra solo DD/MM/AAAA.
    if (!v) return '';
    var s = String(v).replace('T', ' ');
    var m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ ](\d{1,2}):(\d{2})(?::(\d{2}))?/);
    if (!m) return String(s).slice(0, 16);
    var base = m[3] + '/' + m[2] + '/' + m[1];
    // 23:59:59 = convenio de "solo fecha" (fin del dia)
    if (/ 23:59:59$/.test(s)) return base;
    var hh = m[4], mi = m[5];
    if (hh && mi) return base + ' ' + hh + ':' + mi;
    return base;
}

// ============================================================
// Unified API Config page (Configuracion de APIs)
// SMS + Voz merged per country, Correo (SMTP) separate.
// ============================================================
// Countries supported for unified SMS+Voz groups. Extra SMS-only countries
// (argentina/chile from pricing) still appear if they hold an SMS config.
var UNIFIED_CONFIG_ORDER = [
    { code: 'MX', label: 'Mexico' },
    { code: 'CO', label: 'Colombia' },
    { code: 'PE', label: 'Peru' },
    { code: 'AR', label: 'Argentina' },
    { code: 'CL', label: 'Chile' }
];

function _countryLabel(code) {
    var k = (code || '').toUpperCase();
    for (var i = 0; i < UNIFIED_CONFIG_ORDER.length; i++) {
        if (UNIFIED_CONFIG_ORDER[i].code === k) return UNIFIED_CONFIG_ORDER[i].label;
    }
    return VOICE_COUNTRY_LABELS[(code || '').toLowerCase()] || code || 'Pais';
}

// Friendly heading for the fallback block holding legacy rows with no country.
var UNIFIED_EXTRA_LABEL = 'Otros';

// Some legacy SMS configs stored an empty/non-ISO `country`. Infer the ISO
// code from the config name (Mexico/Colombia/Peru/... ) so those rows are not
// dropped and still show under the right country block on the unified page.
function _countryFromNameOrCode(code, name) {
    var k = (code || '').toString().trim();
    var kUpper = k.toUpperCase();
    var n = (name || '').toString().trim().toLowerCase();
    // Exact ISO code match first (MX, mx, CO, pe ...).
    if (kUpper && (VOICE_COUNTRY_LABELS[k.toLowerCase()] || UNIFIED_CONFIG_ORDER.some(function(x) { return x.code === kUpper; }))) {
        return kUpper;
    }
    // Fall back to matching by name OR by the raw code text (e.g. a
    // legacy country field stored as "mexico" / "Colombia" / "Mexico ").
    var scan = function(t) {
        if (!t) return '';
        t = t.toLowerCase();
        for (var i = 0; i < UNIFIED_CONFIG_ORDER.length; i++) {
            if (UNIFIED_CONFIG_ORDER[i].label.toLowerCase() === t) return UNIFIED_CONFIG_ORDER[i].code;
        }
        for (var vk in VOICE_COUNTRY_LABELS) {
            if (vk === t || String(VOICE_COUNTRY_LABELS[vk]).toLowerCase() === t) return vk.toUpperCase();
        }
        return '';
    };
    return scan(n) || scan(k);
}

async function renderUnifiedConfig(container) {
    _configPageMode = 'unified';
    if (state.user.role !== 'admin') { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
    container.innerHTML = loadingHtml();
    try {
        var res = await Promise.all([
            api('/api/config/sms'),
            api('/api/config/voice'),
            loadPage('voice'),
            loadPage('sms')
        ]);
        const { _voiceConfigCardHtml } = res[2];
        const { mountSmsAudit, _smsConfigCardHtml } = res[3];
        var smsConfigs = (res[0].configs || []).slice();
        var voiceConfigs = (res[1].configs || []).slice();

        // Index by country (case-insensitive, first wins). Fall back to the
        // config name when country is empty so legacy rows are not dropped.
        var smsByCountry = {};
        smsConfigs.forEach(function(c) {
            var k = _countryFromNameOrCode(c.country, c.name);
            if (!k) k = '_extra';
            if (!smsByCountry[k]) smsByCountry[k] = c;
        });
        var voiceByCountry = {};
        voiceConfigs.forEach(function(c) {
            var k = _countryFromNameOrCode(c.country, c.name);
            if (!k) k = '_extra';
            if (!voiceByCountry[k]) voiceByCountry[k] = c;
        });

        // Union of countries, ordered: canonical list first, then any SMS extras.
        var countries = [];
        var seen = {};
        var pushCc = function(code) {
            code = (code || '').toUpperCase();
            if (!code) code = '_extra';
            if (seen[code]) return;
            seen[code] = true;
            countries.push(code);
        };
        UNIFIED_CONFIG_ORDER.forEach(function(x) { pushCc(x.code); });
        smsConfigs.forEach(function(c) { pushCc(_countryFromNameOrCode(c.country, c.name)); });
        voiceConfigs.forEach(function(c) { pushCc(_countryFromNameOrCode(c.country, c.name)); });

        var countryBlocks = countries.map(function(cc) {
            var label = cc === '_extra' ? UNIFIED_EXTRA_LABEL : _countryLabel(cc);
            var sms = smsByCountry[cc];
            var voice = voiceByCountry[cc];
            var smsHtml = sms ? _smsConfigCardHtml(sms)
                : '<div class="card mb-3" style="border-style:dashed;"><div class="card-body"><h3 style="margin:0;margin-bottom:4px;">SMS <span class="badge badge-blue">' + escapeHtml(cc) + '</span></h3><p class="text-secondary" style="font-size:13px;margin-bottom:12px;">Sin configuracion SMS para ' + escapeHtml(label) + '.</p><button type="button" class="btn btn-outline btn-sm" onclick="addSmsConfigForCountry(\'' + escapeHtml(cc) + '\', \'' + escapeHtml(label) + '\')">+ Crear configuracion SMS</button></div></div>';
            var voiceHtml = voice ? _voiceConfigCardHtml(voice)
                : '<div class="card mb-3" style="border-style:dashed;"><div class="card-body"><h3 style="margin:0;margin-bottom:4px;">Voz (电呼) <span class="badge badge-blue">' + escapeHtml(cc) + '</span></h3><p class="text-secondary" style="font-size:13px;margin-bottom:12px;">Sin configuracion de Voz para ' + escapeHtml(label) + '.</p><button type="button" class="btn btn-outline btn-sm" onclick="addVoiceConfigForCountry(\'' + escapeHtml(cc) + '\', \'' + escapeHtml(label) + '\')">+ Crear configuracion de Voz</button></div></div>';
            return '<div class="card mb-4" style="border:1px solid var(--border,#E2E8F0);"><div class="card-header" style="display:flex;align-items:center;gap:10px;"><h3 style="margin:0;">' + escapeHtml(label) + ' <span class="badge badge-blue">' + escapeHtml(cc) + '</span></h3><span class="badge badge-secondary" style="margin-left:auto;">SMS + Voz</span></div><div class="card-body" style="display:grid;grid-template-columns:1fr 1fr;gap:16px;">' + (sms || voice ? '<div>' + smsHtml + '</div>' + '<div>' + voiceHtml + '</div>' : '<div class="text-secondary">Sin configuraciones para este pais.</div>') + '</div></div>';
        }).join('');

        // Unified config: SMS+Voz grouped by country, plus Correo (SMTP).
        // Envios por APP lives on its own page (#/email-senders) so it can be
        // independently permissioned via the sidebar menu.
        container.innerHTML =
            '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Configuracion de APIs</h1></div>' +
            '<div class="alert alert-info mb-4"><div class="card-body" style="padding:12px;">SMS y Voz se configuran juntos aqui, agrupados por <strong>País</strong> (Mexico/Colombia/Peru). Cada pais usa sus propias credenciales e infiere el proveedor: con URL+AppID+AccessKey se activa <strong>Infinity</strong>; si faltan, las llamadas quedan deshabilitadas. El Correo (SMTP) se configura aparte, abajo.</div></div>' +
            '<section class="card mb-4" id="sms-audit"></section>' +
            countryBlocks +
            '<div id="unified-email-body"></div>';

        mountSmsAudit(container);
        emailView('renderEmailConfig', document.getElementById('unified-email-body'));
    } catch (e) {
        container.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    }
}

// ============================================================
// Voice Config (admin) - one card per country, like API SMS config
// ============================================================
var VOICE_COUNTRY_LABELS = { mx: 'Mexico', co: 'Colombia', pe: 'Peru', ar: 'Argentina' };


// ============================================================
// Retencion de contactos por categoria de empleado
// ============================================================
var retentionState = { categories: [], autoClear: null };

function retentionLabel(days) {
    var n = parseInt(days, 10);
    return n + (n === 1 ? ' dia' : ' dias');
}

function retentionDaysOptions(selected) {
    var sel = parseInt(selected, 10);
    if (!sel || sel < 1 || sel > 7) sel = 7;
    var opts = '';
    for (var d = 1; d <= 7; d++) {
        opts += '<option value="' + d + '"' + (d === sel ? ' selected' : '') + '>' +
            d + (d === 1 ? ' dia' : ' dias') + '</option>';
    }
    return opts;
}

async function renderRetention(container) {
    var isAdmin = state.user.role === 'admin';
    var newBtn = isAdmin
        ? '<button class="btn btn-primary btn-sm" onclick="showCategoryModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nueva categoria</button>'
        : '';
    var clearCard = isAdmin
        ? '<div class="card" id="retention-clear-card"><div class="card-header"><h3>Limpieza automatica</h3></div><div class="card-body"><div class="loading">Cargando...</div></div></div>'
        : '';
    container.innerHTML =
        '<h1 style="margin-bottom:4px;">Retencion de Contactos por Categoria</h1>' +
        '<p style="color:var(--text-secondary);margin-bottom:20px;">Clasifique a los empleados y defina cuantos dias se conservan sus contactos. Esta regla reemplaza la limpieza diaria total: cada dia se eliminan solo los contactos mas antiguos que el plazo de la categoria de su propietario.</p>' +
        '<div class="card mb-4" id="retention-cats-card"><div class="card-header" style="display:flex;justify-content:space-between;align-items:center;"><h3>Categorias de empleados</h3>' + newBtn + '</div><div class="card-body" style="padding:0;"><div class="loading">Cargando...</div></div></div>' +
        clearCard;
    if (isAdmin) {
        await Promise.all([loadCategoriesForRetention(), loadAutoClearForRetention()]);
    } else {
        await loadCategoriesForRetention();
    }
}

function loadCategoriesForRetention() {
    return api('/api/user-categories').then(function(d) {
        retentionState.categories = d.categories || [];
        renderRetentionCategories();
    }).catch(function(e) {
        var body = document.querySelector('#retention-cats-card .card-body');
        if (body) body.innerHTML = '<div class="alert alert-danger">' + escapeHtml(e.message || 'Error al cargar') + '</div>';
    });
}

function loadAutoClearForRetention() {
    return api('/api/config/auto-clear').then(function(d) {
        retentionState.autoClear = d;
        renderRetentionAutoClear();
    }).catch(function(e) {
        var body = document.querySelector('#retention-clear-card .card-body');
        if (body) body.innerHTML = '<div class="alert alert-danger">' + escapeHtml(e.message || 'Error al cargar') + '</div>';
    });
}

function renderRetentionCategories() {
    var body = document.querySelector('#retention-cats-card .card-body');
    if (!body) return;
    var cats = retentionState.categories || [];
    if (!cats.length) {
        body.innerHTML = '<div class="empty-state">Sin categorias</div>';
        return;
    }
    var canManage = (state.user.role === 'admin' || state.user.role === 'team_admin');
    var rows = cats.map(function(c) {
        var isDefault = c.is_default;
        var count = (typeof c.user_count === 'number') ? c.user_count : null;
        var actions = canManage
            ? '<button class="btn btn-ghost btn-sm" onclick="showCategoryModal(' + c.id + ')">Editar</button>' +
              (isDefault ? '' : ' <button class="btn btn-danger btn-sm" onclick="deleteCategory(' + c.id + ')">Eliminar</button>')
            : '';
        return '<tr>' +
            '<td style="font-weight:600;">' + escapeHtml(c.name) + (isDefault ? ' <span class="badge badge-blue">por defecto</span>' : '') + '</td>' +
            '<td data-ui>' + retentionLabel(c.retention_days) + '</td>' +
            '<td>' + (count !== null ? count : '-') + '</td>' +
            '<td style="text-align:right;white-space:nowrap;">' + actions + '</td>' +
        '</tr>';
    }).join('');
    body.innerHTML =
        '<div class="table-container"><table>' +
            '<thead><tr><th>Categoria</th><th>Retencion de contactos</th><th>Empleados</th><th style="text-align:right;">Acciones</th></tr></thead>' +
            '<tbody>' + rows + '</tbody>' +
        '</table></div>' +
        '<p style="padding:12px 16px 0;color:var(--text-secondary);font-size:12px;">Una categoria con 0 dias conserva sus contactos para siempre. Los empleados que se quedan SIN categoria pasan a retencion de 1 dia (sus contactos se eliminan al dia siguiente). Los contactos sin propietario nunca se eliminan.</p>';
}

function renderRetentionAutoClear() {
    var body = document.querySelector('#retention-clear-card .card-body');
    if (!body || !retentionState.autoClear) return;
    var cfg = retentionState.autoClear;
    var lastRun = cfg.last_run_at ? formatDate(cfg.last_run_at) : 'Sin ejecuciones';
    var checked = cfg.enabled ? 'checked' : '';
    var statusLine = cfg.last_run_status && cfg.last_run_status !== 'ok'
        ? '<span style="color:var(--danger);">' + escapeHtml(cfg.last_run_status) + '</span>'
        : 'OK';
    body.innerHTML =
        '<div style="display:flex;flex-direction:column;gap:16px;">' +
            '<label style="display:flex;align-items:center;gap:10px;cursor:pointer;">' +
                '<input type="checkbox" id="retention-enabled" ' + checked + ' style="width:18px;height:18px;accent-color:var(--primary);">' +
                '<span>Activar limpieza automatica diaria (solo contactos vencidos por categoria)</span>' +
            '</label>' +
            '<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">' +
                '<label for="retention-time" style="font-weight:500;">Hora de ejecucion:</label>' +
                '<input type="time" id="retention-time" class="form-control" style="width:auto;" value="' + escapeHtml(cfg.time || '03:00') + '">' +
                '<button class="btn btn-primary btn-sm" onclick="saveAutoClear()">Guardar</button>' +
                '<button class="btn btn-secondary btn-sm" onclick="runAutoClearNow()">Ejecutar ahora</button>' +
            '</div>' +
            '<div style="font-size:13px;color:var(--text-secondary);border-top:1px solid var(--border);padding-top:12px;">' +
                '<div>Ultima ejecucion: <strong>' + lastRun + '</strong></div>' +
                '<div>Contactos eliminados en la ultima ejecucion: <strong>' + (cfg.last_run_count || 0) + '</strong> (' + statusLine + ')</div>' +
            '</div>' +
        '</div>';
}

function saveAutoClear() {
    var enabled = document.getElementById('retention-enabled').checked;
    var time = document.getElementById('retention-time').value;
    api('/api/config/auto-clear', { method: 'PUT', body: { enabled: enabled, time: time } }).then(function(d) {
        retentionState.autoClear = d;
        renderRetentionAutoClear();
        showToast('Configuracion guardada', 'success');
    }).catch(function(e) { showToast(e.message || 'Error', 'error'); });
}

function runAutoClearNow() {
    if (!panelConfirm('Ejecutar ahora la limpieza de contactos vencidos segun las categorias?')) return;
    api('/api/config/auto-clear/run-now', { method: 'POST' }).then(function(d) {
        showToast('Limpieza completada: ' + d.deleted + ' contacto(s) eliminados', 'success');
        loadAutoClearForRetention();
    }).catch(function(e) { showToast(e.message || 'Error', 'error'); });
}

function showCategoryModal(id) {
    var cat = null;
    if (id) {
        cat = (retentionState.categories || []).find(function(c) { return c.id === id; });
        if (!cat) return;
    }
    var title = cat ? 'Editar categoria' : 'Nueva categoria';
    var nameVal = cat ? escapeHtml(cat.name) : '';
    var daysVal = cat ? cat.retention_days : 7;
    var body =
        '<form id="category-form" onsubmit="saveCategory(event, ' + (id || 'null') + ')">' +
            '<div class="form-group"><label>Nombre de la categoria</label><input type="text" name="name" class="form-control" required maxlength="100" value="' + nameVal + '" placeholder="Ej. Ventas, Cobranza, Administrador"></div>' +
            '<div class="form-group"><label>Dias de retencion de contactos</label><select data-ui name="retention_days" class="form-control" required>' + retentionDaysOptions(daysVal) + '</select><small style="color:var(--text-secondary);">Cuantos dias se conservan los contactos de los empleados de esta categoria (de 1 a 7 dias).</small></div>' +
            '<div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Guardar</button></div>' +
        '</form>';
    showModal(title, body);
}

async function saveCategory(event, id) {
    event.preventDefault();
    var form = event.target;
    var payload = { name: form.name.value.trim(), retention_days: parseInt(form.retention_days.value, 10) };
    if (!payload.name) { showToast('El nombre es obligatorio', 'error'); return; }
    if (isNaN(payload.retention_days) || payload.retention_days < 1 || payload.retention_days > 7) { showToast('Los dias deben estar entre 1 y 7', 'error'); return; }
    try {
        if (id) {
            await api('/api/user-categories/' + id, { method: 'PUT', body: payload });
        } else {
            await api('/api/user-categories', { method: 'POST', body: payload });
        }
        hideModal();
        showToast('Categoria guardada', 'success');
        loadCategoriesForRetention();
    } catch (e) { showToast(e.message || 'Error', 'error'); }
}

function deleteCategory(id) {
    if (!panelConfirm('Eliminar esta categoria? Los empleados de esta categoria quedaran SIN categoria y sus contactos pasaran a retencion de 1 dia.')) return;
    api('/api/user-categories/' + id, { method: 'DELETE' }).then(function() {
        showToast('Categoria eliminada', 'success');
        loadCategoriesForRetention();
    }).catch(function(e) { showToast(e.message || 'Error', 'error'); });
}

// ============================================================
// Shared SMS and email quota display
// ============================================================
state.myQuota = null; // {role, sms:{used,limit,remaining,enforced}, email:{...}}

async function refreshMyQuota() {
    try { state.myQuota = await api('/api/my/send-quota'); }
    catch (e) { state.myQuota = null; }
    return state.myQuota;
}

// Compose a quota banner for one channel (sms | email). Returns '' when the
// channel is not enforced for this role.
function quotaBannerHTML(channel, selectedCount) {
    var q = state.myQuota;
    if (!q) return '';
    var info = q[channel];
    if (!info || !info.enforced) return '';
    if (channel === 'sms' && info.available === false)
        return '<div class="alert">' + smsText('Canal SMS no disponible', '短信通道不可用') + '</div>';
    var n = selectedCount || 0;
    var remaining = info.limit > 0 ? (info.limit - info.used) : null;
    var after = (remaining === null) ? null : (remaining - n);
    var label = channel === 'sms' ? 'SMS' : 'Correos';
    if (channel === 'sms' && info.country_limit) {
        const detail = 'SMS ' + escapeHtml(info.country.toUpperCase()) + ': ' + info.country_used + '/' + info.country_limit +
            ' · Total: ' + info.total_used + '/' + (info.total_limit || 'sin límite');
        return '<div class="alert ' + (after < 0 ? 'alert-error' : '') + '">' + detail +
            ' · Disponibles: <strong>' + Math.max(0, remaining) + '</strong>' +
            (after < 0 ? ' · La selección supera el límite.' : '') + '</div>';
    }
    if (remaining === null) {
        return '<div class="alert" style="margin:0 0 16px;background:#F0FDF4;color:#15803D;border:1px solid #BBF7D0;">Hoy: <strong>' + info.used + '</strong> ' + label.toLowerCase() + ' enviados (sin limite diario).</div>';
    }
    if (after < 0) {
        return '<div class="alert alert-error" style="margin:0 0 16px;">Limite diario de ' + label + ': <strong>' + info.limit + '</strong>. Hoy ya enviaste <strong>' + info.used + '</strong>; con los <strong>' + n + '</strong> seleccionados superas el limite por <strong>' + Math.abs(after) + '</strong>. Quita destinatarios.</div>';
    }
    if (after === 0) {
        return '<div class="alert" style="margin:0 0 16px;background:#FFFBEB;color:#B45309;border:1px solid #FDE68A;">Hoy: <strong>' + info.used + '/' + info.limit + '</strong> ' + label.toLowerCase() + '. Los <strong>' + n + '</strong> seleccionados ocupan justo el resto del dia.</div>';
    }
    return '<div class="alert" style="margin:0 0 16px;background:#EFF6FF;color:#1D4ED8;border:1px solid #BFDBFE;">Hoy: <strong>' + info.used + '/' + info.limit + '</strong> ' + label.toLowerCase() + '. Restan <strong>' + remaining + '</strong>; despues de esta seleccion quedarian <strong>' + after + '</strong>.</div>';
}

// Whether a send button should be disabled for the given channel + selection.
function quotaExceeded(channel, selectedCount) {
    var q = state.myQuota;
    if (!q) return false;
    var info = q[channel];
    if (!info || !info.enforced || info.limit <= 0) return false;
    return (info.used + (selectedCount || 0)) > info.limit;
}

function applyQuotaUI(channel, bannerElId, btnId, selectedCount) {
    var banner = document.getElementById(bannerElId);
    if (banner) banner.innerHTML = quotaBannerHTML(channel, selectedCount);
    var btn = document.getElementById(btnId);
    if (btn && !btn.dataset.busy) {
        var ex = !!btn.dataset.paused || (channel !== 'sms' && quotaExceeded(channel, selectedCount));
        btn.disabled = ex;
        btn.style.opacity = ex ? '0.6' : '';
        btn.style.cursor = ex ? 'not-allowed' : '';
    }
}

var SMS_PRICING_COUNTRIES = [
    { code: 'MX', name: 'Mexico' },
    { code: 'CO', name: 'Colombia' },
    { code: 'PE', name: 'Peru' },
    { code: 'AR', name: 'Argentina' },
    { code: 'CL', name: 'Chile' }
];

async function addSmsPricing() {
    var msg = document.getElementById('sp-msg');
    if (msg) msg.innerHTML = '';
    var country = document.getElementById('sp-country');
    var countryName = '';
    var priceInput = document.getElementById('sp-new-price');
    if (!country || !country.value) { if (msg) msg.innerHTML = '<div class="alert alert-error">Seleccione un pais.</div>'; return; }
    for (var i = 0; i < SMS_PRICING_COUNTRIES.length; i++) {
        if (SMS_PRICING_COUNTRIES[i].code === country.value) { countryName = SMS_PRICING_COUNTRIES[i].name; break; }
    }
    var price = parseFloat(priceInput.value);
    if (isNaN(price) || price < 0) { if (msg) msg.innerHTML = '<div class="alert alert-error">Ingrese un precio valido.</div>'; return; }
    try {
        await api('/api/config/sms/pricing', { method: 'POST', body: { country: country.value, country_name: countryName, unit_price: price } });
        if (msg) msg.innerHTML = '<div class="alert alert-success">Precio por SMS (' + escapeHtml(countryName) + ') agregado.</div>';
        emailView('renderEmailPricing', document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

async function saveSmsCountryPricing(configId) {
    var msg = document.getElementById('sp-msg');
    if (msg) msg.innerHTML = '';
    var input = document.getElementById('sp-sms-' + configId);
    if (!input) return;
    var price = parseFloat(input.value);
    if (isNaN(price) || price < 0) { if (msg) msg.innerHTML = '<div class="alert alert-error">Ingrese un precio por SMS valido.</div>'; return; }
    try {
        await api('/api/config/sms/pricing/' + configId, { method: 'PUT', body: { unit_price: price } });
        if (msg) msg.innerHTML = '<div class="alert alert-success">Precio por SMS actualizado.</div>';
        emailView('renderEmailPricing', document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

async function deleteSmsPricing(configId) {
    var msg = document.getElementById('sp-msg');
    if (msg) msg.innerHTML = '';
    if (!panelConfirm('Seguro que desea eliminar el precio por SMS de este pais?')) return;
    try {
        await api('/api/config/sms/pricing/' + configId, { method: 'DELETE' });
        if (msg) msg.innerHTML = '<div class="alert alert-success">Precio por SMS eliminado.</div>';
        emailView('renderEmailPricing', document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

// ============================================================
// AI Assist panel (#/ai-assist) — streams ChatGPT answers via SSE.
// The server relay (/api/ai/assist) returns text/event-stream; we read it
// with a Reader loop and render the tokens progressively (typewriter).
// ============================================================
var _aiStreamCtrl = null;
var _aiHistory = [];

function renderAiAssist(container) {
    container.innerHTML =
        '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Asistente IA (ChatGPT)</h1>' +
        '<div class="card mb-4"><div class="card-body">' +
            '<p class="text-secondary text-sm" style="margin-bottom:10px;">Pega codigo o describe una tarea y el asistente (GPT) respondera en tiempo real. ' +
            'La clave se lee del entorno del servidor (<code>OPENAI_API_KEY</code>); nada se guarda en la base de datos.</p>' +
            '<div class="form-group"><label>Instruccion</label>' +
                '<select id="ai-role" class="mb-2" style="width:100%;max-width:420px;">' +
                    '<option value="review">Revisar codigo (buscar bugs, riesgos y mejoras)</option>' +
                    '<option value="refactor">Sugerir refactorizacion / simplificacion</option>' +
                    '<option value="explain">Explicar que hace este codigo</option>' +
                    '<option value="test">Escribir casos de prueba</option>' +
                    '<option value="free">Consulta libre</option>' +
                '</select></div>' +
            '<div class="form-group"><label>Prompt / codigo</label>' +
                '<textarea id="ai-prompt" rows="9" placeholder="Pega aqui el codigo o describe tu pregunta..."></textarea></div>' +
            '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">' +
                '<button class="btn btn-primary" id="ai-send-btn" onclick="handleAiSend()">Consultar</button>' +
                '<button class="btn btn-secondary" style="display:none;" id="ai-stop-btn" onclick="handleAiStop()">Detener</button>' +
                '<span id="ai-status" class="text-secondary text-sm"></span>' +
            '</div>' +
        '</div></div>' +
        '<div class="card"><div class="card-header" style="display:flex;justify-content:space-between;align-items:center;"><h2>Respuesta</h2>' +
            '<div><button class="btn btn-secondary btn-sm" onclick="aiCopyResponse()">Copiar</button> <button class="btn btn-secondary btn-sm" onclick="aiClearResponse()">Limpiar</button></div></div>' +
            '<div class="card-body"><div id="ai-output" class="ai-output" style="white-space:pre-wrap;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;line-height:1.6;max-height:560px;overflow:auto;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;padding:14px 16px;color:#1E293B;">' +
                '<span class="text-secondary">La respuesta aparece aqui...</span></div></div></div>';
    appendAiStatus(); // show config status (key present or missing)
}

function appendAiStatus() {
    var el = document.getElementById('ai-status');
    if (!el) return;
    api('/api/ai/status').catch(function() { return { configured: false }; }).then(function(d) {
        if (!el) return;
        el.innerHTML = d.configured
            ? '<span style="color:#15803D;">OpenAI configurado ✓</span>'
            : '<span style="color:#B45309;">OpenAI NO configurado (OPENAI_API_KEY ausente)</span>';
    }).catch(function() {});
}

function aiRoleSystem() {
    var role = (document.getElementById('ai-role') || {}).value || 'free';
    var map = {
        review: 'Eres un revisor senior de codigo para una plataforma SMS/email marketing (Python Flask + JS SPA). ' +
                'Analiza bugs, problemas de seguridad, SQL/inyeccion, concurrencia y rendimiento. Responde en espanol, ' +
                'estructura la salida como: 1) Problemas (gravedad, ubicacion archivo:linea), 2) Riesgos, 3) Sugerencias concretas.',
        refactor: 'Eres un experto en refactorizacion. Propone simplificaciones concretas (helpers reutilizables, eliminacion ' +
                 'de duplicados, mejoras de legibilidad) manteniendo el comportamiento. Responde en espanol con ejemplos de codigo.',
        explain: 'Explica que hace este codigo paso a paso, en espanol, de forma clara y didactica, senalando partes clave.',
        test: 'Escribe casos de prueba concretos (pytest para Python / casos manuales para frontend) cubriendo casos limite. ' +
              'Responde en espanol con codigo listo para usar.',
        free: ''
    };
    return map[role] || '';
}

async function handleAiSend() {
    var prompt = (document.getElementById('ai-prompt') || {}).value || '';
    if (!prompt.trim()) { showToast('Escribe un prompt primero', 'error'); return; }
    var out = document.getElementById('ai-output');
    var status = document.getElementById('ai-status');
    var sendBtn = document.getElementById('ai-send-btn');
    var stopBtn = document.getElementById('ai-stop-btn');
    // Abort any previous stream first.
    if (_aiStreamCtrl) { try { _aiStreamCtrl.abort(); } catch (e) {} _aiStreamCtrl = null; }
    var ctrl = new AbortController();
    _aiStreamCtrl = ctrl;
    out.innerHTML = '<span class="text-secondary">Conectando...</span>';
    if (sendBtn) sendBtn.disabled = true;
    if (stopBtn) stopBtn.style.display = 'inline-block';
    if (status) status.textContent = '';
    try {
        var res = await fetch('/api/ai/assist', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'include',
            signal: ctrl.signal,
            body: JSON.stringify({
                role: (document.getElementById('ai-role') || {}).value || 'free',
                prompt: prompt,
                system: aiRoleSystem()
            })
        });
        var ct = res.headers.get('Content-Type') || '';
        if (ct.indexOf('application/json') !== -1 || !ct) {
            var errData = {};
            try { errData = await res.json(); } catch (e) {}
            if (res.status === 401) { handleSessionExpiry(errData.error); }
            throw new Error(errData.error || ('HTTP ' + res.status));
        }
        out.innerHTML = '<span class="text-secondary">Analizando...</span>';
        var reader = res.body.getReader();
        var decoder = new TextDecoder();
        var buf = '';
        var fullText = '';
        var started = false;
        while (true) {
            var r = await reader.read();
            if (r.done) break;
            buf += decoder.decode(r.value, { stream: true });
            // Server sends "data: ...\n\nNEEDLE\n" per token; split on that marker.
            var parts = buf.split('\nNEEDLE\n');
            buf = parts.pop();
            for (var i = 0; i < parts.length; i++) {
                var frame = parts[i];
                var dline = frame.split('\n').filter(function(l) { return l.indexOf('data: ') === 0; });
                for (var j = 0; j < dline.length; j++) {
                    var payload = dline[j].substring(6).trim();
                    if (payload === '[DONE]') continue;
                    try {
                        var obj = JSON.parse(payload);
                    } catch (e) { continue; }
                    if (obj && obj.text) {
                        if (!started) { out.innerHTML = ''; started = true; }
                        fullText += obj.text;
                        out.textContent = fullText;
                        out.scrollTop = out.scrollHeight;
                    }
                }
            }
        }
        if (!started) {
            out.innerHTML = '<span class="text-secondary">(sin contenido recibido)</span>';
        } else if (fullText.trim()) {
            _aiHistory.push({ role: 'assistant', text: fullText });
            appendAiStatus();
        }
    } catch (err) {
        if (err.name === 'AbortError') {
            out.innerHTML += '\n\n<span class="text-secondary">[Generacion detenida]</span>';
        } else {
            out.innerHTML = '<span style="color:#DC2626;">' + escapeHtml(err.message || 'Error') + '</span>';
            appendAiStatus();
        }
    } finally {
        if (sendBtn) sendBtn.disabled = false;
        if (stopBtn) stopBtn.style.display = 'none';
        if (status) status.textContent = '';
        _aiStreamCtrl = null;
    }
}

function handleAiStop() {
    if (_aiStreamCtrl) {
        try { _aiStreamCtrl.abort(); } catch (e) {}
        _aiStreamCtrl = null;
    }
}

function aiCopyResponse() {
    var out = document.getElementById('ai-output');
    if (!out) return;
    var txt = out.textContent || '';
    if (!txt) return;
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(txt).then(function() { showToast('Copiado al portapapeles', 'success'); })
            .catch(function() { fallbackCopyAi(txt); });
    } else { fallbackCopyAi(txt); }
}

function fallbackCopyAi(txt) {
    var ta = document.createElement('textarea');
    ta.value = txt; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); showToast('Copiado', 'success'); } catch (e) {}
    document.body.removeChild(ta);
}

function aiClearResponse() {
    var out = document.getElementById('ai-output');
    if (out) out.innerHTML = '<span class="text-secondary">La respuesta aparece aqui...</span>';
}

// ============================================================
// Initialize
// ============================================================
checkAuth();
