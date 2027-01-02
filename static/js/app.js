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

const modalOverlay = document.getElementById('modal-overlay');

// Browsers can send a drag's click to the common ancestor of its two endpoints.
function trackBackdrop(overlay, close) {
    let pressed = false;
    const reset = () => { pressed = false; };
    overlay.addEventListener('pointerdown', event => {
        pressed = event.target === overlay;
    }, true);
    overlay.addEventListener('pointerup', event => {
        if (event.target !== overlay) reset();
    }, true);
    overlay.addEventListener('pointercancel', reset, true);
    overlay.addEventListener('click', close);
    return {
        reset,
        consume(event) {
            const valid = pressed && event.target === overlay;
            reset();
            return valid;
        }
    };
}

const modalBackdrop = trackBackdrop(modalOverlay, closeModal);

function showModal(title, bodyHtml) {
    modalBackdrop.reset();
    clearBatch();
    document.getElementById('modal-title').textContent = title;
    document.getElementById('modal-body').innerHTML = bodyHtml;
    modalOverlay.style.display = 'flex';
}

function hideModal() {
    modalBackdrop.reset();
    const entry = document.getElementById('quick-entry');
    if (entry?.dataset.saving === 'true') return;
    entry?.remove();
    clearExtensionPanel();
    if (document.querySelector('#modal-body form[data-batch] [data-busy]')) return;
    clearBatch();
    modalOverlay.style.display = 'none';
}

function closeModal(event) {
    if (!event) return hideModal();
    if (modalBackdrop.consume(event) && !document.querySelector('#modal-body form')) {
        hideModal();
    }
}

// ============================================================
// Auth
// ============================================================
const employeePortal=document.documentElement.dataset.portal==='employee';
document.getElementById('exit-work')?.addEventListener('click',logout);
document.getElementById('login-form').addEventListener('submit', async function(e) {
    e.preventDefault();
    var username = document.getElementById('login-username').value.trim();
    var password = document.getElementById('login-password').value;
    var errorEl = document.getElementById('login-error');
    errorEl.style.display = 'none';
    try {
        var data = await api('/api/auth/login', { method: 'POST', body: { username, password, portal:employeePortal?'employee':'panel' } });
        state.user = (await api('/api/auth/me')).user;
        document.getElementById('login-password').value='';
        showMainApp();
    } catch (err) {
        errorEl.textContent = err.message;
        errorEl.style.display = 'block';
    }
});

async function checkAuth() {
    // Embedded bubble panel: skip sidebar/dashboard, render the compact
    // quick-send view directly inside the native WebView panel.
    const contact = location.hash === '#/quick-contact-embed';
    const isEmbed = contact || location.hash.startsWith('#/quick-send-embed');
    if (isEmbed && !employeePortal) {
        try {
            var d = await api('/api/auth/me');
            state.user = d.user;
            if(state.user.role==='staff_member')return showMainApp();
            if (contact) {
                if (WorkWatch.required(state.user)) return;
                return contactEntry.open(true);
            }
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
    document.getElementById('account-switch')?.remove();
    window.MobileNative?.applyScreen?.(null);
    if (document.body.classList.contains('embed-body')) {
        scheduleEmployeeExpiry(null);
        WorkWatch.clear();
        clearBatch();
        return renderEmbedLogin();
    }
    document.getElementById('login-form').hidden=false;
    document.getElementById('wrong-portal').hidden=true;
    clearAttendance();
    document.querySelectorAll('dialog.hire').forEach(d=>d.close());
    if(['staff-onboarding','lead-staff','my-profile','staff-roster'].includes(state.currentPage)) document.getElementById('page-content')?.replaceChildren();
    scheduleEmployeeExpiry(null);
    WorkWatch.clear();
    clearExtensionPanel();
    document.querySelectorAll('dialog.sms-check').forEach(d=>d.close());
    clearBatch();
    if (['/', '/panel'].includes(location.pathname) && /^https?:$/.test(location.protocol) &&
        !window.Capacitor?.isNativePlatform?.()) {
        history.replaceState(history.state, '', '/login' + location.search + location.hash);
    }
    document.getElementById('login-screen').style.display = 'flex';
    document.getElementById('main-layout').style.display = 'none';
}

function returnToAdmin() {
    const hash=sessionStorage.getItem('admin-return') || '';
    sessionStorage.removeItem('admin-return');
    history.replaceState(null,'','/panel'+(hash.startsWith('#/')?hash:''));
    location.reload();
}

async function exitImpersonation() {
    try {
        await api('/api/auth/impersonate/exit',{method:'POST'});
        returnToAdmin();
    } catch(error) { alert(error.message); }
}

function accountBar(user) {
    document.getElementById('account-switch')?.remove();
    const info=user.impersonation;
    if(!info && user.role!=='admin') return;
    const bar=document.createElement(info?'aside':'button');
    bar.id='account-switch';
    if(!info) {
        bar.className='btn btn-secondary btn-sm';
        bar.textContent='Cambiar cuenta';
        bar.dataset.impersonate='';
        document.querySelector('.topbar-right').prepend(bar);
        return;
    }
    bar.className='switch-banner';
    const details=document.createElement('strong');
    details.translate=false;
    details.textContent=info.admin_username+' → '+info.target_username+' ('+info.target_role+')';
    bar.append(details);
    for(const label of [
        info.bypass_guards?'Sin bloqueos':'Vista real',
        info.log_mode==='silent'?'Silencioso':'Con nota',
        info.bypass_guards && info.real_must_change_password && 'Cambio de contraseña omitido',
        info.bypass_guards && info.real_work_phase && 'Control de turno omitido'
    ].filter(Boolean)) {
        const span=document.createElement('span');
        span.textContent=label;
        bar.append(span);
    }
    const button=document.createElement('button');
    button.className='btn btn-secondary';
    button.textContent='Volver a Admin';
    button.onclick=exitImpersonation;
    bar.append(button);
    document.querySelector('.main-content').prepend(bar);
}

document.addEventListener('click',async event=>{
    const trigger=event.target.closest('[data-impersonate]');
    if(!trigger || state.user?.role!=='admin' || state.user.impersonation) return;
    const uid=trigger.dataset.impersonate;
    const dialog=document.createElement('dialog');
    dialog.id='switch-dialog';
    dialog.innerHTML=`<form>
        <h2>Cambiar cuenta</h2>
        <fieldset ${uid?'hidden':''}>
            <input name="q" type="search" placeholder="Usuario, nombre o número de empleado">
            <select name="role"><option value="">Todos los roles</option></select>
            <select name="team_id"><option value="">Todos los equipos</option></select>
        </fieldset>
        <select name="target" required translate="no" size="${uid?1:6}"></select>
        <label><input name="bypass" type="checkbox" checked> Sin bloqueos</label>
        <small>Desmarca para ver los bloqueos reales de turno y contraseña.</small>
        <select name="mode"><option value="silent">Silencioso</option><option value="note">Con nota</option></select>
        <input hidden name="note" maxlength="200" placeholder="Nota de auditoría sin datos sensibles">
        <output role="alert"></output>
        <div><button type="button" class="btn btn-secondary">Cancelar</button>
        <button type="submit" class="btn btn-primary" disabled>Cambiar cuenta</button></div>
    </form>`;
    document.body.append(dialog);
    const form=dialog.querySelector('form'),fields=form.elements, submit=dialog.querySelector('[type=submit]');
    const status=dialog.querySelector('output'), target=fields.namedItem('target');
    let seq=0, busy=false;
    dialog.onclose=()=>dialog.remove();
    dialog.oncancel=e=>{if(busy)e.preventDefault();};
    dialog.querySelector('button').onclick=()=>{if(!busy)dialog.close();};
    fields.mode.onchange=()=>fields.note.hidden=fields.mode.value!=='note';
    async function load(){
        const id=++seq;
        submit.disabled=true;
        target.replaceChildren();
        status.textContent='';
        const params=new URLSearchParams({q:fields.q.value,role:fields.role.value,team_id:fields.team_id.value});
        if(uid) params.set('target_user_id',uid);
        try {
            const data=await api('/api/auth/impersonate/targets?'+params);
            if(id!==seq || !dialog.open)return;
            if(fields.role.length===1)for(const r of data.roles)fields.role.add(new Option(r,r));
            if(fields.team_id.length===1)for(const t of data.teams){
                const opt=new Option(t.username,t.id);
                opt.translate=false;
                fields.team_id.add(opt);
            }
            for(const u of data.targets)target.add(new Option([u.username,u.full_name,u.number,u.role].filter(Boolean).join(' · '),u.id));
            submit.disabled=!target.length;
            if(!target.length)status.textContent='Sin resultados';
        } catch(error){if(id===seq)status.textContent=error.message;}
    }
    dialog.querySelector('fieldset').oninput=load;
    form.onsubmit=async e=>{
        e.preventDefault();
        if(busy || !target.value || submit.disabled)return;
        busy=submit.disabled=true;
        form.inert=true;
        try {
            sessionStorage.setItem('admin-return',location.hash);
            const body={target_user_id:Number(target.value), bypass_guards:fields.bypass.checked,
                log_mode:fields.mode.value,note:fields.note.hidden?'':fields.note.value};
            const result=await api('/api/auth/impersonate',{method:'POST',body});
            location.replace(result.redirect);
        } catch(error){status.textContent=error.message;busy=submit.disabled=form.inert=false;}
    };
    dialog.showModal();
    await load();
});

function showMainApp() {
    if(!employeePortal && state.user.role==='staff_member')return location.replace('/empleado#/my-profile');
    if(employeePortal && state.user.role!=='staff_member'){
        showLogin();
        document.getElementById('login-form').hidden=true;
        document.getElementById('wrong-portal').hidden=false;
        return;
    }
    accountBar(state.user);
    if (WorkWatch.required(state.user)) return;
    if (location.pathname === '/login') {
        history.replaceState(history.state, '', '/panel' + location.search + location.hash);
    }
    document.body.classList.toggle('staff-only',staffOnly(state.user.role)||state.user.role==='staff_member');
    WorkWatch.mount(state.user);
    clearExtensionPanel();
    document.getElementById('login-screen').style.display = 'none';
    document.getElementById('main-layout').style.display = 'flex';
    window.MobileNative?.applyScreen?.(state.user);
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
    roleEl.textContent = state.user.group_lead && state.user.role !== 'trainer' ? smsText('Líder de grupo','组长') : state.user.role_label || state.user.role;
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
    document.getElementById('staff-home').style.display=canReview(state.user)?'flex':'none';
    document.getElementById('cases-home').style.display=canImport(state.user)?'flex':'none';
    document.getElementById('payroll-home').style.display=canImport(state.user)?'flex':'none';
    applyRoleSidebar(role, state.user.sidebar, perms, state.user.team_settlement, state.user.agent_voice, state.user.blocked_pages);
    personnelMenu(state.user);
    const requestedPage = hashPage();
    if(role==='staff_member'||canEnter(state.user,requestedPage)) return navigateTo(requestedPage);
    if (trainerCanNavigate(state.user, requestedPage)) return navigateTo(requestedPage);
    if(staffOnly(role)||requestedPage === 'staff-onboarding') return navigateTo('staff-onboarding');
    if (role === 'data_agent') {
        closeSidebar();
        return navigateTo(hashPage() || 'agent-report');
    }
    const requested = hashPage();
    if (['case-imports','payroll','account-stages'].includes(requested)) return navigateTo(requested);
    const known = Array.from(document.querySelectorAll('.sidebar-nav [data-page]')).some(el=>el.dataset.page===requested);
    navigateTo(known ? requested : 'dashboard');
    syncSystemBubble();
}

// Re-check grants on return to a manager tab, without reloading unrelated forms.
let managerRefresh = 0;
async function refreshManagerMenu() {
    const prior = state.user;
    if (document.hidden || document.body.classList.contains('embed-body') || prior?.role !== 'team_admin') return;
    const generation = ++managerRefresh;
    try {
        const {user} = await api('/api/auth/me');
        if (generation !== managerRefresh || state.user !== prior) return;
        if (prior.id !== user.id || prior.role !== user.role) return location.reload();
        // Keep the open editor and in-flight directory requests on the same viewer.
        const before = {...prior};
        Object.assign(prior,user);
        document.getElementById('staff-home').style.display=canReview(user)?'flex':'none';
        document.getElementById('cases-home').style.display=canImport(user)?'flex':'none';
        document.getElementById('payroll-home').style.display=canImport(user)?'flex':'none';
        if (['case-imports','payroll'].includes(state.currentPage) && !canImport(user)) navigateTo('dashboard');
        applyRoleSidebar(user.role,user.sidebar,user.permissions,user.team_settlement,false,user.blocked_pages);
        personnelMenu(user);
        if(state.currentPage==='staff-roster'&&!user.staff_roster) navigateTo('dashboard');
        if (state.currentPage === 'staff-onboarding' && !canReview(user)) navigateTo('dashboard');
        if ((state.currentPage === 'settlement' &&
             (before.team_settlement !== user.team_settlement || before.team_export !== user.team_export)) ||
            (state.currentPage === 'agent-report' &&
             before.permissions.includes('agent-report') !== user.permissions.includes('agent-report')) ||
            user.blocked_pages?.includes(state.currentPage)) navigateTo(state.currentPage);
        if(state.currentPage==='work-quality' && !user.permissions.includes('work-quality'))navigateTo('dashboard');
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
function renderReload(content) {
    const message = smsText('Sistema actualizado, recargue la página', '系统已更新，请刷新页面');
    const button = document.createElement('button');
    button.textContent = smsText('Recargar', '刷新页面');
    button.onclick = () => location.reload();
    content.replaceChildren(message, button);
}

function renderAccessDenied(content) {
    content.innerHTML =
        '<div class="empty-state" style="margin-top:48px;">' +
            '<h3>Acceso denegado</h3>' +
            '<p class="text-secondary">Este modulo esta reservado para el Administrador del Sistema.</p>' +
        '</div>';
}

function hashPage(){return location.hash.replace(/^#\//,'').split('?')[0];}
function canEnter(user,page){
    return (page==='my-profile'&&user?.role==='staff_member') ||
        (page==='staff-roster'&&user?.staff_roster) ||
        (page==='lead-staff'&&user?.role==='data_agent'&&user.group_lead&&user.permissions.includes('agent-report'));
}
let attendanceTimer, attendanceSeq=0;
function clearAttendance(){
    clearTimeout(attendanceTimer);
    ++attendanceSeq;
    clearAttendanceBadges();
}
function clearAttendanceBadges(){
    document.querySelectorAll('[data-absence-count],[data-dual-count],[data-absence-dashboard],[data-dual-dashboard]').forEach(el=>el.remove());
}
function drawAttendance(result){
    const menu=document.querySelector('[data-personnel="staff-roster"]');
    const dashboard=document.querySelector('[data-attendance-slot]');
    clearAttendanceBadges();
    draw(result,false);
    if(result.pending_bind_requests)draw(result.pending_bind_requests,true);
    function draw({count,items},dual){
        if(!count)return;
        const badge=document.createElement('b');
        badge.dataset[dual?'dualCount':'absenceCount']='';
        badge.className='absence-badge';
        const title=smsText('Segundas cuentas pendientes','待审批双号绑定');
        badge.textContent=dual?smsText('2ª','双号')+' · '+count:count;
        badge.title=dual?title:smsText('Sin fichar 09:30 VE','09:30 VE 未打卡');
        menu?.append(badge);
        if(!dashboard)return;
        const card=document.createElement('section');
        card.dataset[dual?'dualDashboard':'absenceDashboard']='';
        card.className='absence-banner';
        card.translate=false;
        const heading=document.createElement('strong');
        heading.textContent=(dual?title:smsText('Cuentas sin fichar a las 09:30 VE','09:30 VE 未打卡账号'))+' · '+count;
        card.append(heading);
        const groups=new Map();
        for(const item of items){
            if(!groups.has(item.team_id))groups.set(item.team_id,[]);
            groups.get(item.team_id).push(item);
        }
        for(const [team,rows] of groups){
            const line=document.createElement('div'),summary=document.createElement('span');
            summary.textContent=rows[0].team_name+' ('+rows.length+') · '+rows.slice(0,4).map(r=>
                r.employee_number+' '+r.full_name+' ('+r.username+')'+(r.late_checkin_ve?
                    smsText(' · Entrada tardía ',' · 迟到已上线 ')+r.late_checkin_ve:'')).join(', ')+(rows.length>4?' …':'');
            const link=document.createElement('a');
            link.className='btn btn-danger btn-sm';
            link.href='#/staff-roster?bindings='+team;
            link.textContent=smsText('Revisar cuentas de trabajo','前往工作账号绑定处理');
            line.append(summary,link);
            card.append(line);
        }
        dashboard.append(card);
    }
}
async function refreshAttendance(){
    clearTimeout(attendanceTimer);
    const viewer=state.user, seq=++attendanceSeq;
    if(document.body.classList.contains('embed-body') || !viewer?.staff_roster || !['admin','team_admin'].includes(viewer.role))return clearAttendance();
    if(document.hidden)return;
    try{
        const result=await api('/api/staff/bindings/no-checkin-alerts?with_dual=1');
        if(seq!==attendanceSeq||state.user!==viewer)return;
        drawAttendance(result);
        document.querySelector('[data-attendance]')?.dispatchEvent(new CustomEvent('attendance',{detail:result}));
    }catch{
        if(seq===attendanceSeq)drawAttendance({count:0});
    }finally{
        if(seq===attendanceSeq&&state.user===viewer)attendanceTimer=setTimeout(refreshAttendance,30000);
    }
}
window.addEventListener('staff-bindings-changed',refreshAttendance);
document.addEventListener('visibilitychange',refreshAttendance);
function personnelMenu(user){
    refreshAttendance();
    document.querySelectorAll('[data-personnel]').forEach(a=>a.style.display=canEnter(user,a.dataset.personnel)?'flex':'none');
}
function canImport(user) {
    return user?.role==='admin' || (user?.role==='team_admin' && user.case_import===true);
}
function staffOnly(role){return role==='hr_recruiter'||role==='trainer';}
function canReview(user){
    return user && (staffOnly(user.role)||user.role==='admin'||
        (user.staff_onboarding && user.role==='team_admin'));
}
function trainerCanNavigate(user, page) {
    return user?.role === 'trainer' && user.group_lead &&
        ((page === 'agent-report' && user.permissions.includes(page)) ||
         (page === 'voice-cdr' && user.agent_voice));
}

function navigateTo(page) {
    if (document.getElementById('shift-required')) return;
    usersPage?.cancelSearch();
    // A late response from a previous route may only update its detached view.
    const previous = document.getElementById('page-content');
    const content = previous.cloneNode(false);
    previous.querySelectorAll('dialog.hire').forEach(d=>d.close());
    previous.replaceWith(content);
    page=page.split('?')[0];
    document.getElementById('cases-home')?.classList.remove('active');
    document.getElementById('payroll-home')?.classList.remove('active');
    if(page==='account-stages'){
        const u=state.user;
        page=(u?.role==='admin'||(u?.role==='team_admin'&&u.permissions?.includes('users'))) && !u.blocked_pages?.includes('users')?'users':'dashboard';
        history.replaceState(null,'','#/'+page);
    }
    if(state.user?.role==='staff_member'){
        page='my-profile';
        if(hashPage()!==page) history.replaceState(null,'','#/my-profile');
    }
    document.querySelectorAll('[data-personnel]').forEach(a=>a.classList.toggle('active',a.dataset.personnel===page));
    if(canEnter(state.user,page)){
        state.currentPage=page;
        closeSidebar();
        document.querySelectorAll('.sidebar-nav [data-page],#staff-home').forEach(a=>a.classList.remove('active'));
        import('./staff/roster.js').then(m=>{
            if(content.isConnected&&canEnter(state.user,page)) return m.mount(content,page);
        },()=>{
            if(content.isConnected && state.currentPage===page)renderReload(content);
        });
        return;
    }
    if(staffOnly(state.user?.role) && !trainerCanNavigate(state.user, page)){
        page='staff-onboarding';
        if(location.hash!=='#/staff-onboarding') history.replaceState(null,'','#/staff-onboarding');
    }
    document.getElementById('staff-home')?.classList.toggle('active',page==='staff-onboarding');
    if(page==='staff-onboarding'&&canReview(state.user)){
        state.currentPage=page;
        closeSidebar();
        document.querySelectorAll('.sidebar-nav [data-page]').forEach(el=>el.classList.remove('active'));
        import('./staff/workbench.js').then(m=>{
            if(content.isConnected&&canReview(state.user)) m.mount(content);
        },()=>{
            if(content.isConnected && state.currentPage===page)renderReload(content);
        });
        return;
    }
    if (state.user && ['data_agent','trainer'].includes(state.user.role)) {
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
        case 'payroll':
            if (!canImport(state.user)) return renderAccessDenied(content);
            document.getElementById('payroll-home').classList.add('active');
            pageAction('payroll','mount',[content],content);
            break;
        case 'case-imports':
            if (!canImport(state.user)) return renderAccessDenied(content);
            document.getElementById('cases-home').classList.add('active');
            pageAction('cases','mount',[content],content);
            break;
        case 'agent-report':
            if (state.user?.role === 'admin' || (['team_admin','data_agent','trainer'].includes(state.user?.role)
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
    if (!employeePortal && (document.body.classList.contains('embed-body') ||
        location.hash === '#/quick-contact-embed')) return location.reload();
    if(employeePortal && state.user?.role!=='staff_member')return;
    var hash = hashPage() || 'dashboard';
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
                '<div class="stat-card"><div class="stat-label">Promesas</div><div class="stat-value" style="font-size:22px;">' + (stats.total_promises || 0) + '</div></div>' +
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
                '<div class="stat-card"><div class="stat-label">Promesas</div><div class="stat-value" style="font-size:22px;">' + (stats.total_promises || 0) + '</div></div>' +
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
    if(container.isConnected && state.user?.staff_roster){
        const slot=document.createElement('div');
        slot.dataset.attendanceSlot='';
        container.prepend(slot);
        refreshAttendance();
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
let settlementRequest = 0;
function nextSettlement() { return ++settlementRequest; }
function currentSettlement() { return settlementRequest; }
const pageLoaders = {
    payroll: () => import('./pages/payroll.js'),
    cases: () => import('./pages/cases.js'),
    reports: () => import('./pages/reports.js'),
    config: () => import('./pages/config.js'),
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
    if (name === 'cases' || name === 'payroll') return {};
    if (name === 'config') return {
        SMS_PRICING_COUNTRIES, VOICE_COUNTRY_LABELS, applyRoleSidebar, emailView,
        handleSessionExpiry, hideModal, loadPage, loadingHtml, menuRestriction, panelConfirm,
        renderAccessDenied, retentionLabel, roleMenuCatalog, showModal, showToast,
        invalidateRoles() { usersPage?.invalidateRoles(); },
        setUnifiedMode() { _configPageMode = 'unified'; }
    };
    if (name === 'reports') return {
        ROLE_BADGE, ROLE_LABELS, currentSettlement, formatCost, formatDuration, formatPrice,
        hideModal, loadingHtml, nextSettlement, showModal, showOwnExtension, showToast, timeAgo
    };
    if (name === 'records') return {
        changeReportDay, copySmsContent, downloadRecordsCsv, formatFullDate, getStatusBadge,
        loadRecordsFilters, loadingHtml, recordsExportButton, recordsPagination, renderAccessDenied,
        validRecordsSelection
    };
    if (name === 'sms') return {
        trackBackdrop,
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
    const route = state.currentPage;
    let page;
    try {
        page = await loadPage(name);
    } catch {
        if (viewer === state.user && view?.isConnected && route === state.currentPage) {
            if (container) renderReload(container);
            else showToast(smsText('Sistema actualizado, recargue la página', '系统已更新，请刷新页面'), 'error');
        }
        return;
    }
    try {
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

function voiceCdrPlayRecord(...args) { return pageAction('voice', 'voiceCdrPlayRecord', args); }
function voiceCdrDownloadRecord(...args) { return pageAction('voice', 'voiceCdrDownloadRecord', args); }

function renderUserUsage(view, ...args) { return pageAction('reports', 'renderUserUsage', [view, ...args], view); }
function renderMyAccount(view, ...args) { return pageAction('reports', 'renderMyAccount', [view, ...args], view); }
function renderMyTeam(view, ...args) { return pageAction('reports', 'renderMyTeam', [view, ...args], view); }
function renderAllTeams(view, ...args) { return pageAction('reports', 'renderAllTeams', [view, ...args], view); }
function renderTeamStats(view, ...args) { return pageAction('reports', 'renderTeamStats', [view, ...args], view); }
function renderSettlement(view, ...args) { return pageAction('reports', 'renderSettlement', [view, ...args], view); }
function renderWorkQuality(view, ...args) { return pageAction('reports', 'renderWorkQuality', [view, ...args], view); }

function renderTeamApiConfig(view, ...args) { return pageAction('config', 'renderTeamApiConfig', [view, ...args], view); }
function renderRolePermissions(view, ...args) { return pageAction('config', 'renderRolePermissions', [view, ...args], view); }
function renderUnifiedConfig(view, ...args) { return pageAction('config', 'renderUnifiedConfig', [view, ...args], view); }
function renderRetention(view, ...args) { return pageAction('config', 'renderRetention', [view, ...args], view); }
function renderAiAssist(view, ...args) { return pageAction('config', 'renderAiAssist', [view, ...args], view); }
function addSmsPricing(...args) {
    return pageAction('config', 'addSmsPricing', args);
}
function saveSmsCountryPricing(...args) {
    return pageAction('config', 'saveSmsCountryPricing', args);
}
function deleteSmsPricing(...args) {
    return pageAction('config', 'deleteSmsPricing', args);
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
        const prefix = path.startsWith('/api/activity') ? 'actividad' :
            (path.startsWith('/api/email/') ? 'registros_correo' : 'registros_sms');
        const { native } = await downloadBlob(blob, prefix + '_' + todayLocalStr() + '.csv');
        if (truncated) {
            showToast('Exportados ' + exported + ' de ' + total + ' registros (limite). Afina los filtros para el resto.', 'warning');
        } else if (!native) {
            showToast('Exportacion completada (' + exported + ' registros)', 'success');
        }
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

function menuRestriction(role, id) {
    if (role === 'group-lead') return ['agent-report','voice-cdr'].includes(id)
        ? 'Según asignación' : smsText('Sin acceso', '无访问权限');
    if (role === 'admin') return '';
    if (id === 'agent-report') return role === 'data_agent' ? 'Según asignación' : role === 'team_admin' ? '' : 'Solo gestión';
    if (role === 'data_agent') return ['records','email-records','voice-cdr','voice-cdr-stats','extension-stats'].includes(id) ? 'Según asignación' : 'Solo informe';
    if (role === 'team_admin' && id === 'work-quality') return '';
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
        if (role==='staff_member'){el.style.display='none';return;}
        if (role==='data_agent' || role==='trainer') {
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
        if (role === 'team_admin' && id==='agent-report') visible = perms.includes(id);
        if (role !== 'admin' && id==='work-quality') visible = role==='team_admin' && perms.includes(id);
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

// The sidebar may already be localized when app.js runs.
// Keep original labels for both the role editor and the new-role dialog.
const roleMenuCatalog = Array.from(document.querySelectorAll('.sidebar-nav [data-page]'), el => {
    const span = el.querySelector('span');
    return {id: el.dataset.page, label: window.panelSourceText?.(span) || span?.textContent || el.dataset.page};
});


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
// Voice Config (admin) - one card per country, like API SMS config
// ============================================================
var VOICE_COUNTRY_LABELS = { mx: 'Mexico', co: 'Colombia', pe: 'Peru', ar: 'Argentina' };


function retentionLabel(days) {
    var n = parseInt(days, 10);
    return n + (n === 1 ? ' dia' : ' dias');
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

// ============================================================
// Initialize
// ============================================================
checkAuth();
