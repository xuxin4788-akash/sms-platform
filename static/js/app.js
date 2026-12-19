// Native confirmation dialogs are outside the DOM translation pass.
function panelConfirm(message) {
    return window.confirm(window.panelText ? window.panelText(message) : message);
}

/* ============================================================
   SMS Marketing Platform - Frontend Application
   ============================================================ */

// ============================================================
// State Management
// ============================================================
// Business timezone: the operations team is Venezuela-based. All displayed
// timestamps render in America/Caracas (UTC-4, no DST) regardless of the
// visitor's browser timezone. Stored values are naive UTC (ISO strings).
var APP_TZ = 'America/Caracas';

// Fecha local de negocio (Venezuela) en formato YYYY-MM-DD; no depende de la
// zona horaria del navegador.
function todayLocalStr() {
    try {
        const parts = new Intl.DateTimeFormat('en-CA', {
            timeZone: APP_TZ, year: 'numeric', month: '2-digit', day: '2-digit'
        }).formatToParts(new Date());
        const values = Object.fromEntries(parts.map(p => [p.type, p.value]));
        return values.year + '-' + values.month + '-' + values.day;
    } catch (e) {
        return new Date(Date.now() - 4 * 3600000).toISOString().slice(0, 10);
    }
}

// Untouched filters follow midnight in Caracas, even in a long-lived tab.
// Editing either boundary pins both so a manual range never moves overnight.
function withToday(filters = {}, includeTime = false) {
    const start = () => todayLocalStr() + (includeTime ? ' 00:00:00' : '');
    const end = () => todayLocalStr() + (includeTime ? ' 23:59:59' : '');
    let from, to;
    return {
        ...filters,
        get dateFrom() { return from === undefined ? start() : from; },
        get dateTo() { return to === undefined ? end() : to; },
        set dateFrom(value) { if (to === undefined) to = end(); from = value; },
        set dateTo(value) { if (from === undefined) from = start(); to = value; }
    };
}

const state = {
    user: null,
    currentPage: 'dashboard',
    dashboard: withToday({ userId: '', users: null, reportTz: 'local', hourlyDate: '' }),
    myAccount: withToday(),
    myTeam: withToday({ userId: '', tab: 'sms' }),
    allTeams: withToday(),
    userUsage: withToday(),
    contacts: { page: 1, perPage: 20, total: 0, totalPages: 0, search: '', groupId: '', remark: '',
      smsMin: '', smsMax: '', callsMin: '', callsMax: '', sort: 'calls_asc' },
    records: withToday({ page: 1, perPage: 20, total: 0, totalPages: 0, status: '', search: '' }),
    activity: withToday({ page: 1, perPage: 25, total: 0, kind: '', team: '', account: '', search: '' }),
    sendPhones: [],
    sendMode: 'manual',
};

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

async function api(url, options = {}) {
    const defaults = { headers: { 'Content-Type': 'application/json' }, credentials: 'include' };
    const config = { ...defaults, ...options };
    if (config.body && typeof config.body === 'object' && !(config.body instanceof FormData)) {
        config.body = JSON.stringify(config.body);
    }
    if (config.body instanceof FormData) { delete config.headers['Content-Type']; }
    const res = await fetch(url, config);
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (res.status === 401) {
        handleSessionExpiry(data.error);
        throw new Error(data.error || 'Sesion expirada');
    }
    if (res.status===403 && (data.shift_required || data.watch_disabled)) {
        if (data.watch_disabled || !state.user?.work_watch) location.reload();
        else if (!document.getElementById('shift-required')) {
            state.user.work_phase=data.phase;
            WorkWatch.required(state.user);
        }
    }
    if (!res.ok) {
        var detail = (data && data.error) || (data && data.message) || 'Error en la solicitud';
        const error = new Error('HTTP ' + res.status + ': ' + detail);
        if (options.headers?.['X-Report-Refresh']) error.syncState = res.headers.get('X-Report-Sync');
        throw error;
    }
    if (options.headers?.['X-Report-Refresh']) {
        data.syncState = res.headers.get('X-Report-Sync');
        data.readTime = res.headers.get('Date');
        data.syncFinished = Number(res.headers.get('X-Report-Finished'));
    }
    if (url==='/api/auth/me') scheduleEmployeeExpiry(data.user);
    return data;
}

// ============================================================
// Utilities
// ============================================================
// Idempotency key for SMS sends: survives UI retries so a repeated submit never
// double-sends (server dedupes on sms_records.request_id). A fresh UUID on every
// click would make each retry look like a NEW task after a network timeout, and
// the operator-accepted SMS would be sent again. Instead the ref is bound to
// (recipients + content) and kept in sessionStorage until the server reports a
// TERMINAL result, so:
//   - 10 rapid clicks / retries after a timeout  -> same ref, server dedupes
//   - page refresh keeps unconfirmed tasks alive -> same ref is restored
//   - changing recipients or content             -> new ref (a new task)
function newClientRef() {
    if (typeof crypto !== 'undefined' && crypto.randomUUID) return crypto.randomUUID();
    return 'r' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
}
function smsPayloadKey(phones, content, legacy = false) {
    const norm = (phones || []).map(p => String(p || '').replace(/\s+/g, '')).filter(Boolean).sort();
    let h = 0;
    const src = legacy ? norm.join('') + String(content || '') : JSON.stringify([norm, String(content || '')]);
    for (let i = 0; i < src.length; i++) h = ((h << 5) - h + src.charCodeAt(i)) | 0;
    const prefix = legacy ? 'sms_ref_sms_' : 'sms_' + state.user.id + '_';
    return prefix + (h >>> 0).toString(36) + '_' + norm.length;
}
const smsRefs = new Map();
function savedSmsRef(key) {
    if (smsRefs.has(key)) return smsRefs.get(key);
    try { return sessionStorage.getItem(key); } catch (e) { return null; }
}
function smsQuotaDelta(phones, content) {
    // Only the server knows which members of a saved batch still need quota.
    return savedSmsRef(smsPayloadKey(phones, content)) || savedSmsRef(smsPayloadKey(phones, content, true))
        ? 0 : phones.length;
}
function getSmsClientRef(phones, content) {
    const key = smsPayloadKey(phones, content);
    let ref = savedSmsRef(key);
    if (!ref) {
        // Preserve an outstanding pre-upgrade request across a page reload.
        const oldKey = smsPayloadKey(phones, content, true);
        ref = savedSmsRef(oldKey) || newClientRef();
        try {
            sessionStorage.setItem(key, ref);
            sessionStorage.removeItem(oldKey);
        } catch (e) { /* memory fallback */ }
    }
    smsRefs.set(key, ref);
    return ref;
}
async function submitSms(phones, content, contact_names = {}, ids) {
    const approval = await reviewSms(phones, content, ids);
    if (!approval) return null;
    phones = approval.numbers;
    const key = smsPayloadKey(phones, content);
    const client_ref = getSmsClientRef(phones, content);
    const data = await api('/api/sms/send', {
        method: 'POST', body: { phones, content, contact_names, client_ref, contact_ids:approval.ids, review:approval.review,
            expected_country: state.user.role !== 'admin' ? state.user.sms_country : undefined },
    });
    const c = countSmsResults(data);
    if ((c.sent || c.idempotent) && !c.failed && !c.verifying && !c.verifyingBatch &&
            !data.pending && !c.errors.length && smsRefs.get(key) === client_ref) {
        smsRefs.delete(key);
        try { sessionStorage.removeItem(key); } catch (e) { /* memory fallback */ }
    }
    return data;
}
// Shared SMS send response parser (all three entry points use it). The backend
// returns {records:[{phone,status,msgid}], errors:[...], idempotent?, verifying?};
// quick-send used to read `result.results` which never exists -> always 0.
function countSmsResults(data) {
    const out = { sent: 0, failed: 0, verifying: 0, idempotent: !!data.idempotent, verifyingBatch: !!data.verifying, pendingToo: 0, errors: data.errors || [] };
    (data.records || []).forEach(function(r) {
        if (r.status === 'sent' || r.status === 'delivered') out.sent += 1;
        else if (r.status === 'verifying' || r.status === 'pending') { out.verifying += 1; out.pendingToo += r.status === 'pending' ? 1 : 0; }
        else if (r.status === 'failed') out.failed += 1;
    });
    return out;
}
function showSmsSendToast(data, fallbackMsg) {
    const c = countSmsResults(data);
    const parts = [];
    if (c.sent) parts.push(c.sent + ' aceptado' + (c.sent === 1 ? '' : 's'));
    if (c.verifying) parts.push(c.verifying + ' en verificacion');
    if (c.failed) parts.push(c.failed + ' rechazado' + (c.failed === 1 ? '' : 's'));
    if (c.idempotent) parts.push(data.verifying ? 'ya en proceso/verificacion (envio repetido)' : 'ya completado (envio repetido)');
    let type = 'success';
    if (c.failed > 0 && c.sent === 0 && c.verifying === 0) type = 'error';
    else if ((c.failed > 0 && c.verifying > 0) || c.verifying > 0 || c.verifyingBatch) type = 'warning';
    else if (c.failed > 0) type = 'warning';
    const text = parts.length ? parts.join(', ') : (fallbackMsg || data.message || 'Envio procesado');
    if (c.errors && c.errors.length) showToast(text + ' | ' + c.errors.slice(0, 3).join('; '), type);
    else showToast(text, type);
}
function escapeHtml(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = str;
    return div.innerHTML;
}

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

// Business timezone: the operations team is Venezuela-based. All displayed
// timestamps render in America/Caracas (UTC-4, no DST) regardless of the
// visitor's browser timezone. Stored values are naive UTC (ISO strings).
// (APP_TZ is declared at the top of the file, next to state management.)
function appTodayStr() { return todayLocalStr(); }

function parseAppDate(dateStr) {
    if (!dateStr) return null;
    if (dateStr instanceof Date) return dateStr;
    var raw = String(dateStr).trim();
    if (!raw) return null;
    if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}/.test(raw)) {
        raw = raw.replace(' ', 'T');
        if (!/[zZ]|[+-]\d{2}:?\d{2}$/.test(raw)) raw += 'Z';
    }
    var d = new Date(raw);
    return isNaN(d.getTime()) ? null : d;
}

function formatDate(dateStr) {
    var d = parseAppDate(dateStr);
    if (!d) return '-';
    try {
        return d.toLocaleDateString('es-ES', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit', timeZone: APP_TZ });
    } catch { return dateStr; }
}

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

function smsCharCountCell(r) {
    // SMS character count = Unicode code points of the sent content (see DATA_SPEC 1.5).
    var txt = (r && r.content) ? r.content : '';
    if (!txt) return '<span class="text-secondary">-</span>';
    var n = Array.from(txt).length;
    return '<span style="font-weight:500;color:#334155;" title="' + n + ' caracteres">' + n + '</span>';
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
    if (type === 'activity') { state.activity.page = page; return renderActivityFeed(document.getElementById('page-content')); }
    if (type === 'contacts') { state.contacts.page = page; renderContacts(document.getElementById('page-content')); }
    else if (type === 'records') { state.records.page = page; renderRecords(document.getElementById('page-content')); }
    else if (type === 'contentSearch') { state.contentSearch.page = page; renderContentSearch(document.getElementById('page-content')); }
    else if (type === 'emailRecords') { state.emailRecords.page = page; loadEmailRecords(); }
    else if (type === 'emailReplies') { state.emailReplies.page = page; loadEmailReplies(); }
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
// SMS content rules: GSM-only (no Spanish specific symbols), max 140 chars
// ============================================================
const SMS_MAX_LEN = 140;

// Accented/Spanish characters mapped to their plain ASCII equivalents so the
// message stays in the GSM 03.38 charset (160 chars / SMS instead of UCS2 70).
const SMS_ASCII_MAP = {
  'á': 'a', 'à': 'a', 'ä': 'a', 'â': 'a', 'ã': 'a', 'å': 'a', 'ª': 'a',
  'é': 'e', 'è': 'e', 'ë': 'e', 'ê': 'e',
  'í': 'i', 'ì': 'i', 'ï': 'i', 'î': 'i',
  'ó': 'o', 'ò': 'o', 'ö': 'o', 'ô': 'o', 'õ': 'o', 'º': 'o',
  'ú': 'u', 'ù': 'u', 'ü': 'u', 'û': 'u',
  'Á': 'A', 'À': 'A', 'Ä': 'A', 'Â': 'A', 'Ã': 'A', 'Å': 'A',
  'É': 'E', 'È': 'E', 'Ë': 'E', 'Ê': 'E',
  'Í': 'I', 'Ì': 'I', 'Ï': 'I', 'Î': 'I',
  'Ó': 'O', 'Ò': 'O', 'Ö': 'O', 'Ô': 'O', 'Õ': 'O',
  'Ú': 'U', 'Ù': 'U', 'Ü': 'U', 'Û': 'U',
  'ñ': 'n', 'Ñ': 'N',
  'ç': 'c', 'Ç': 'C',
  '¿': '?', '¡': '!',
  '«': '"', '»': '"', '“': '"', '”': '"', '‘': "'", '’': "'",
  '–': '-', '—': '-', '…': '...', ' ': ' '
};

// Normalize SMS text for the GSM charset: transliterate accented/Spanish
// specific symbols to ASCII and drop any other non-GSM glyphs. Returns the
// cleaned string (length is enforced separately via maxlength / backend).
function normalizeSmsText(text) {
  // NFC-compose first so decomposed accents (e.g. "i" + U+0301, common after
  // paste from some keyboards/phones) fold into the single char the map
  // understands; otherwise the combining mark would be dropped but leave a
  // misleading plain vowel, and non-GSM glyphs could slip through on others.
  var src = String(text == null ? '' : text);
  try { src = src.normalize('NFC'); } catch (e) { /* String.prototype.normalize unavailable */ }
  var out = src.replace(/[^\x00-\x7F]/g, function(ch) {
    if (Object.prototype.hasOwnProperty.call(SMS_ASCII_MAP, ch)) return SMS_ASCII_MAP[ch];
    return '';
  });
  // Collapse the inverted Spanish punctuation that may survive as-is and any
  // remaining non-breaking/control quirks.
  return out;
}

// Apply the SMS rules to an <input>/<textarea>: strips Spanish symbols on
// input and caps the length to SMS_MAX_LEN while preserving the caret.
function applySmsInputRules(el) {
  if (!el) return;
  var original = el.value;
  var cleaned = normalizeSmsText(original);
  if (cleaned.length > SMS_MAX_LEN) cleaned = cleaned.slice(0, SMS_MAX_LEN);
  if (cleaned !== original) {
    var caret = el.selectionStart != null ? el.selectionStart - (original.length - cleaned.length) : null;
    el.value = cleaned;
    if (caret != null) {
      caret = Math.max(0, Math.min(caret, cleaned.length));
      try { el.setSelectionRange(caret, caret); } catch (e) {}
    }
  }
}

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

function smsCopyButton(content) {
  var safe = escapeHtml(content || '').replace(/'/g, '&#39;').replace(/"/g, '&quot;');
  return ' <button type="button" class="btn btn-ghost btn-sm btn-icon" style="flex-shrink:0;padding:2px 4px;vertical-align:middle;" title="Copiar mensaje" onclick="copySmsContent(this.getAttribute(\'data-msg\'), this)" data-msg="' + safe + '"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button>';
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

async function refillPhones(container) {
    const ids = getSelectedUsers().map(u => u.id);
    if (!ids.length) return showToast(smsText('Seleccione agentes activos','请勾选活跃员工'));
    if (!panelConfirm(smsText('Asignar por país a los agentes seleccionados sin extensión, hasta agotar existencias',
        '按国家为已选且有话机权限的员工补分配，跳过已有分机，库存不足时按列表顺序分配') + ' (' + ids.length + ')')) return;
    try {
        const d = await api('/api/users/refill-extensions',{method:'POST',body:{ids}});
        const need = Object.entries(d.shortage).map(([cc,n])=>cc.toUpperCase()+' '+n).join(', ');
        alert(smsText('Asignadas ','已分配 ') + d.assigned + smsText(' · Omitidas ',' · 已跳过 ') + d.skipped +
            (need ? smsText(' · Faltan ',' · 库存缺口 ') + need : ''));
        renderUsers(container);
    } catch (err) { showToast(err.message,'error'); }
}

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
            if (field?.getClientRects().length && !field.disabled && await refreshAgentPools() && field.isConnected && !field.disabled)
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
    clearTimeout(_userSearchTimer);
    ++_userListRequest;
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
        case 'templates': renderTemplates(content); break;
        case 'send': renderSendSMS(content); break;
        case 'records': renderRecords(content); break;
        case 'email':
            renderEmailSend(content); break;
        case 'email-records':
            renderEmailRecords(content, { scope: 'own', title: 'Mis Registros de Correo' }); break;
        case 'email-records-team':
            renderEmailRecords(content, { scope: 'team', title: 'Registros de Correo del Equipo' }); break;
        case 'email-replies':
            renderEmailReplies(content); loadEmailReplies(); break;
        case 'email-config':
            if (!requireAdmin(content)) break;
            _configPageMode = 'sms';
            renderEmailConfig(content); break;
        case 'email-senders':
            renderEmailSendersPage(content); break;
        case 'email-pricing':
            if (!requireAdmin(content)) break;
            renderEmailPricing(content); break;
        case 'voice-config':
            if (!requireAdmin(content)) break;
            _configPageMode = 'sms';
            renderVoiceConfig(content); break;
        case 'api-config':
            if (!requireAdmin(content)) break;
            renderUnifiedConfig(content); break;
        case 'extensions':
            if (!requireAdmin(content)) break;
            renderExtensions(content); break;
        case 'extension-stats':
            renderExtensionStats(content); break;
        case 'retention':
            if (state.user.role !== 'admin' && state.user.role !== 'team_admin') { renderAccessDenied(content); break; }
            renderRetention(content); break;
        case 'ai-assist': renderAiAssist(content); break;
        case 'content-search': renderContentSearch(content); break;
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
            renderActivityFeed(content); break;
        case 'work-quality':
            if (!requireAdmin(content)) break;
            renderWorkQuality(content); break;
        case 'voice-cdr':
            renderVoiceCdr(content); break;
        case 'voice-cdr-stats':
            renderVoiceCdrStats(content); break;
        case 'voice-monitor':
            renderVoiceMonitor(content); break;
        case 'team-api-select':
            if (!requireAdmin(content)) break;
            renderTeamApiConfig(content); break;
        case 'role-permissions': renderRolePermissions(content); break;
        case 'config':
            _configPageMode = 'sms';
            if (state.user.role === 'team_admin') renderAccessDenied(content);
            else renderConfig(content);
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

// ============================================================
// Contacts
// ============================================================
async function renderContacts(container) {
    container.innerHTML = loadingHtml();
    const pendingView = container.firstElementChild;
    try {
        var groups = await api('/api/groups');
        if (!pendingView?.isConnected) return;
        var params = new URLSearchParams({ page: state.contacts.page, per_page: state.contacts.perPage });
        if (state.contacts.search) params.set('search', state.contacts.search);
        if (state.contacts.groupId) params.set('group_id', state.contacts.groupId);
        if (state.contacts.remark) params.set('remark', state.contacts.remark);
        if (state.contacts.smsMin !== '' && state.contacts.smsMin != null) params.set('sms_min', state.contacts.smsMin);
        if (state.contacts.smsMax !== '' && state.contacts.smsMax != null) params.set('sms_max', state.contacts.smsMax);
        if (state.contacts.callsMin !== '' && state.contacts.callsMin != null) params.set('calls_min', state.contacts.callsMin);
        if (state.contacts.callsMax !== '' && state.contacts.callsMax != null) params.set('calls_max', state.contacts.callsMax);
        params.set('sort', state.contacts.sort || 'calls_asc');
        var data = await api('/api/contacts?' + params.toString());
        if (!pendingView?.isConnected) return;
        state.contacts.total = data.total;
        state.contacts.totalPages = data.total_pages;

        var remarkOptions = [
            { value: 'No contactable', label: 'No contactable' },
            { value: 'Promesa de pago', label: 'Promesa de pago' },
            { value: 'Dispuesto a pagar sin fondos', label: 'Dispuesto a pagar sin fondos' },
            { value: 'No dispuesto a pagar', label: 'No dispuesto a pagar' }
        ];
        var remarkSelect = '<select onchange="handleContactRemarkFilter(this.value)"><option value="">Todas las notas</option>' +
            remarkOptions.map(function(r) { return '<option value="' + r.value + '"' + (state.contacts.remark === r.value ? ' selected' : '') + '>' + r.label + '</option>'; }).join('') + '</select>';

        var groupOptions = groups.groups.map(function(g) { return '<option value="' + g.id + '"' + (state.contacts.groupId == g.id ? ' selected' : '') + '>' + escapeHtml(g.name) + '</option>'; }).join('');

        var remarkBadgeMap = {
            'No contactable': 'badge-red',
            'Promesa de pago': 'badge-green',
            'Dispuesto a pagar sin fondos': 'badge-yellow',
            'No dispuesto a pagar': 'badge-orange'
        };

        var rows = data.contacts.length === 0
            ? '<tr><td colspan="11" class="text-center text-secondary" style="padding:32px;">No hay contactos</td></tr>'
            : data.contacts.map(function(c) {
                var remarkBadge = c.remark ? '<span class="badge ' + (remarkBadgeMap[c.remark] || 'badge-blue') + '">' + escapeHtml(c.remark) + '</span>' : '<span class="text-secondary text-sm">-</span>';
                var activityCell =
                    '<div class="contact-activity">' +
                        '<span class="ca-item" title="SMS enviados"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path></svg>' + Number(c.sms_count || 0) + '</span>' +
                        '<span class="ca-item" title="Llamadas realizadas" style="color:#059669;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"></path></svg>' + Number(c.call_count || 0) + '</span>' +
                        '<span class="ca-item" title="Tiempo total de conversacion" style="color:#7C3AED;">' + formatDuration(Number(c.talk_time || 0)) + '</span>' +
                        '<span class="ca-item" title="Correos enviados" style="color:#2563EB;"><svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"></path><polyline points="22,6 12,13 2,6"></polyline></svg>' + Number(c.email_count || 0) + '</span>' +
                        lastCallCell(c.last_call) +
                    '</div>';
                var fuBadge = '';
                if (c.next_follow_up_at) {
                    var fuDate = new Date(String(c.next_follow_up_at).replace(' ', 'T'));
                    if (!isNaN(fuDate.getTime())) {
                        // El valor guardado es hora local de negocio (America/Caracas); el
                        // vencimiento se decide comparando ese instante (naive + 4h = UTC)
                        // contra el momento actual, independiente de la zona del navegador.
                        var overdueFu = (fuDate.getTime() + 4 * 3600 * 1000) < Date.now();
                        var label = formatShortDate(c.next_follow_up_at);
                        fuBadge = overdueFu
                            ? '<span class="badge badge-red" style="margin-top:4px;" title="Seguimiento vencido">&#9203; Vencida ' + label + '</span>'
                            : '<span class="badge badge-yellow" style="margin-top:4px;" title="Seguimiento prometido">&#9203; ' + label + '</span>';
                    }
                }
                var nameCell = '<strong>' + escapeHtml(c.name) + '</strong>' + fuBadge +
                    (c.app_name ? '<div style="font-size:12px;color:#64748B;margin-top:2px;">' + escapeHtml(c.app_name) + '</div>' : '');
                var amountVal = Number(c.amount || 0);
                var discountVal = Number(c.discount_amount || 0);
                var amountCell = (amountVal || discountVal)
                    ? '<div>$' + amountVal.toFixed(2) + '</div>' +
                      (discountVal ? '<div style="font-size:12px;color:#10B981;">-$' + discountVal.toFixed(2) + '</div>' : '')
                    : '<span class="text-secondary text-sm">-</span>';
                var linkCell = c.payment_link
                    ? '<a href="' + escapeHtml(normalizePaymentLink(c.payment_link)) + '" target="_blank" rel="noopener" class="btn btn-ghost btn-sm btn-icon" title="' + escapeHtml(c.payment_link) + '" style="color:var(--primary);"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"></path><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"></path></svg></a>'
                    : '<span class="text-secondary text-sm">-</span>';
                return '<tr><td>' + nameCell + '</td><td>' + escapeHtml(c.phone) + '</td><td class="text-secondary text-sm">' + escapeHtml(c.email || '-') + '</td><td>' + (c.group_name ? '<span class="badge badge-blue">' + escapeHtml(c.group_name) + '</span>' : '<span class="text-secondary text-sm">Sin grupo</span>') + '</td><td>' + remarkBadge + '</td><td class="text-secondary text-sm" style="white-space:nowrap;">' + escapeHtml(c.owner_name || '-') + '</td><td>' + activityCell + '</td><td>' + amountCell + '</td><td class="text-secondary text-sm">' + escapeHtml(c.notes || '-') + '</td><td>' + linkCell + '</td><td><button class="btn btn-ghost btn-sm btn-icon" onclick="dialZoiper(\'' + escapeHtml(String(c.phone).replace(/'/g, '')) + '\',\'' + escapeHtml(String(c.name || '').replace(/'/g, '')) + '\')" title="Llamar (suena en Zoiper)" style="color:#10B981;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72 12.84 12.84 0 0 0 .7 2.81 2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45 12.84 12.84 0 0 0 2.81.7A2 2 0 0 1 22 16.92z"></path></svg></button><button class="btn btn-ghost btn-sm btn-icon" onclick="showEditContactModal(' + c.id + ')" title="Editar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg></button><button class="btn btn-ghost btn-sm btn-icon" onclick="deleteContact(' + c.id + ')" title="Eliminar" style="color:var(--danger);"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg></button></td></tr>';
            }).join('');

        var initialHtml =
            '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Contactos</h1><div class="flex gap-2" style="flex-wrap:wrap"><button class="btn btn-secondary btn-sm" id="open-quick-entry" onclick="contactEntry.open()">' + smsText('Registro rápido','快速录入') + '</button><button class="btn btn-secondary btn-sm" onclick="showImportModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="17 8 12 3 7 8"></polyline><line x1="12" y1="3" x2="12" y2="15"></line></svg> Importar CSV</button><button class="btn btn-primary btn-sm" onclick="showAddContactModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nuevo Contacto</button></div></div>' +
            '<div class="card"><div class="card-body" style="padding-bottom:0;"><div class="toolbar"><input type="text" class="search-input" placeholder="Buscar por nombre, telefono..." value="' + escapeHtml(state.contacts.search) + '" onkeyup="handleContactSearch(event)"><select onchange="handleContactGroupFilter(this.value)"><option value="">Todos los grupos</option>' + groupOptions + '</select>' + remarkSelect + '</div>' +
            '<div class="toolbar" style="padding-top:0;flex-wrap:wrap;gap:8px;">' +
              '<span class="filter-label">SMS:</span>' +
              '<input type="number" min="0" class="act-input" placeholder="min" value="' + (state.contacts.smsMin === '' ? '' : state.contacts.smsMin) + '" onchange="setContactFilter(\'smsMin\',this.value)" title="SMS minimo">' +
              '<span class="filter-sep">-</span>' +
              '<input type="number" min="0" class="act-input" placeholder="max" value="' + (state.contacts.smsMax === '' ? '' : state.contacts.smsMax) + '" onchange="setContactFilter(\'smsMax\',this.value)" title="SMS maximo">' +
              '<span class="filter-label">Llamadas:</span>' +
              '<input type="number" min="0" class="act-input" placeholder="min" value="' + (state.contacts.callsMin === '' ? '' : state.contacts.callsMin) + '" onchange="setContactFilter(\'callsMin\',this.value)" title="Llamadas minimo">' +
              '<span class="filter-sep">-</span>' +
              '<input type="number" min="0" class="act-input" placeholder="max" value="' + (state.contacts.callsMax === '' ? '' : state.contacts.callsMax) + '" onchange="setContactFilter(\'callsMax\',this.value)" title="Llamadas maximo">' +
              '<select onchange="setContactFilter(\'sort\',this.value)" title="Ordenar por actividad">' +
                '<option value="calls_asc"' + (state.contacts.sort === 'calls_asc' ? ' selected' : '') + '>Menos llamadas</option>' +
                '<option value="calls_desc"' + (state.contacts.sort === 'calls_desc' ? ' selected' : '') + '>Mas llamadas</option>' +
                '<option value="sms_asc"' + (state.contacts.sort === 'sms_asc' ? ' selected' : '') + '>Menos SMS</option>' +
                '<option value="sms_desc"' + (state.contacts.sort === 'sms_desc' ? ' selected' : '') + '>Mas SMS</option>' +
                '<option value="newest"' + (state.contacts.sort === 'newest' ? ' selected' : '') + '>Mas recientes</option>' +
              '</select>' +
              '<button class="btn btn-sm btn-secondary" onclick="resetContactFilters()">Limpiar</button>' +
            '</div>' +
            '</div><div class="table-container"><table><thead><tr><th>Nombre</th><th>Telefono</th><th>Correo</th><th>Grupo</th><th>Nota</th><th>Cuenta</th><th>Actividad</th><th>Monto</th><th>Observaciones</th><th>Link</th><th>Acciones</th></tr></thead><tbody>' + rows + '</tbody></table></div>' + renderPagination(data, 'contacts') + '</div>';
        container.innerHTML = initialHtml;
        applyMobileTableLabels(container);
    } catch (err) { if (!pendingView?.isConnected) return;
        console.error('renderContacts error:', err);
        container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
    }
}

function handleContactSearch(event) {
    if (event.key === 'Enter') { state.contacts.search = event.target.value; state.contacts.page = 1; renderContacts(document.getElementById('page-content')); }
}

function handleContactGroupFilter(groupId) {
    state.contacts.groupId = groupId; state.contacts.page = 1; renderContacts(document.getElementById('page-content'));
}

function handleContactRemarkFilter(remark) {
    state.contacts.remark = remark; state.contacts.page = 1; renderContacts(document.getElementById('page-content'));
}

function setContactFilter(key, value) {
    state.contacts[key] = (key === 'sort') ? value : value.replace(/[^0-9]/g, '');
    if (key !== 'sort' && state.contacts[key] !== '' && Number(state.contacts[key]) < 0) state.contacts[key] = '';
    state.contacts.page = 1;
    renderContacts(document.getElementById('page-content'));
}

function resetContactFilters() {
    state.contacts.search = ''; state.contacts.groupId = ''; state.contacts.remark = '';
    state.contacts.smsMin = ''; state.contacts.smsMax = '';
    state.contacts.callsMin = ''; state.contacts.callsMax = '';
    state.contacts.sort = 'calls_asc'; state.contacts.page = 1;
    renderContacts(document.getElementById('page-content'));
}

// Keep a separate submitted APP field, including a legacy
// selection on edit. Search text never becomes a new APP name.
function bindContactAppSearch(apps, current = '') {
    const field = document.querySelector('#modal-body input[name="app_name"]');
    const group = field.closest('.form-group');
    group.classList.add('contact-app-picker');
    group.querySelector('label').htmlFor = 'contact-app-search';
    field.insertAdjacentHTML('beforebegin',
        '<input type="search" id="contact-app-search" role="combobox" autocomplete="off" spellcheck="false" ' +
        'aria-autocomplete="list" aria-controls="contact-app-options" aria-expanded="false">' +
        '<div id="contact-app-options" role="listbox" aria-label="APP" translate="no" hidden></div>');
    const input = group.querySelector('#contact-app-search');
    const list = group.querySelector('[role=listbox]');
    const normalize = s => s.trim().toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g,'');
    const names = [...(apps || [])];
    const existing = names.find(name => name.toLowerCase() === current.toLowerCase());
    // Legacy names may be retained on this contact, never offered as choices.
    if (current && !existing) {
        const note = document.createElement('small');
        note.textContent = smsText('APP anterior fuera de la lista. Puede conservarla, cambiarla o quitarla.',
            '原应用已不在可选列表中，可保留、更换或清除。');
        group.append(note);
        field.addEventListener('change', () => { note.hidden = field.value !== current; });
    }
    field.value = existing || current;
    const options = ['', ...names].map(value => ({
        value, key: normalize(value), label: value || smsText('Sin APP','无应用')
    }));
    input.value = field.value;
    input.placeholder = smsText('Buscar APP por nombre…','输入应用名称搜索…');
    let matches = [], index = -1;
    function close() {
        list.hidden = true;
        input.setAttribute('aria-expanded','false');
        input.removeAttribute('aria-activedescendant');
    }
    function highlight(i) {
        list.children[index]?.setAttribute('aria-selected','false');
        index = i;
        const row = list.children[i];
        if (row && matches[i]) {
            row.setAttribute('aria-selected','true');
            input.setAttribute('aria-activedescendant',row.id);
            if (row.offsetTop < list.scrollTop) list.scrollTop = row.offsetTop;
            else if (row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight)
                list.scrollTop = row.offsetTop + row.offsetHeight - list.clientHeight;
        } else input.removeAttribute('aria-activedescendant');
    }
    function open(query) {
        const key = normalize(query);
        matches = options.filter(o => !key || (o.value && o.key.includes(key)));
        list.replaceChildren();
        for (const [i,opt] of matches.entries()) {
            const row = document.createElement('div');
            row.id = 'contact-app-option-' + i;
            row.setAttribute('role','option');
            row.textContent = opt.label;
            row.onclick = () => choose(i);
            list.append(row);
        }
        if (!matches.length) {
            const empty = document.createElement('div');
            empty.setAttribute('role','status');
            empty.textContent = smsText('Sin coincidencias','未找到匹配的应用');
            list.append(empty);
        }
        list.hidden = false;
        list.scrollTop = 0;
        input.setAttribute('aria-expanded','true');
        const exact = matches.findIndex(o => o.value === field.value);
        highlight(exact >= 0 ? exact : matches.length ? 0 : -1);
    }
    function choose(i) {
        if (!matches[i]) return;
        input.value = field.value = matches[i].value;
        field.dispatchEvent(new Event('change'));
        input.setCustomValidity('');
        close();
    }
    input.onfocus = () => { input.select(); open(''); };
    input.onclick = () => { if (list.hidden) open(input.validity.valid ? '' : input.value); };
    input.oninput = () => {
        const text = input.value.trim().toLowerCase();
        const exact = options.find(o => o.value.toLowerCase() === text);
        input.setCustomValidity(exact ? '' : smsText('Seleccione una APP de la lista','请从列表选择应用'));
        if (exact) {
            field.value = exact.value;
            field.dispatchEvent(new Event('change'));
        }
        open(input.value);
    };
    list.onmousedown = event => event.preventDefault();
    input.onblur = close;
    input.onkeydown = event => {
        if (event.isComposing) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            input.value = field.value;
            input.setCustomValidity('');
            close();
        } else if (event.key === 'Enter' && !list.hidden) {
            event.preventDefault();
            choose(index);
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            event.preventDefault();
            if (list.hidden) open(input.validity.valid ? '' : input.value);
            else if (matches.length) highlight((index + (event.key === 'ArrowDown' ? 1 : -1) + matches.length) % matches.length);
        }
    };
}

function showAddContactModal() {
    Promise.all([api('/api/groups').catch(function(){ return {groups: []}; }), api('/api/apps').catch(function(){ return {apps: []}; })]).then(function(results) {
        var data = results[0] || {groups: []}; var appsData = results[1] || {};
        var groups = data.groups || [];
        var opts = groups.map(function(g) { return '<option value="' + g.id + '">' + escapeHtml(g.name) + '</option>'; }).join('');
        var remarkOpts = '<option value="">Sin nota</option><option value="No contactable">No contactable</option><option value="Promesa de pago">Promesa de pago</option><option value="Dispuesto a pagar sin fondos">Dispuesto a pagar sin fondos</option><option value="No dispuesto a pagar">No dispuesto a pagar</option>';
        showModal('Nuevo Contacto', '<form id="add-contact-form" onsubmit="handleAddContact(event)"><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Nombre *</label><input type="text" name="name" required></div><div class="form-group"><label>Telefono *</label><input type="text" name="phone" required placeholder="+34 600 000 000"></div></div><div class="form-group"><label>Correo electronico</label><input type="email" name="email" placeholder="cliente@correo.com"></div><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Grupo</label><select name="group_id"><option value="">Sin grupo</option>' + opts + '</select></div><div class="form-group"><label>Nota</label><select name="remark">' + remarkOpts + '</select></div></div><div class="form-group"><label>APP</label><input type="hidden" name="app_name"></div><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Monto</label><input type="number" name="amount" step="0.01" min="0" placeholder="0.00"></div><div class="form-group"><label>Monto de descuento</label><input type="number" name="discount_amount" step="0.01" min="0" placeholder="0.00"></div></div><div class="form-group"><label>Link de pago</label><input type="text" name="payment_link" placeholder="Ej: liga.com/pago"></div><div class="form-group"><label>Observaciones</label><textarea name="notes" rows="3"></textarea></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Guardar</button></div></form>');
        bindContactAppSearch(appsData.apps);
    }).catch(function(err) {
        // Never let a lookup failure (groups/apps) block the contact form.
        showToast('No se pudo cargar grupos/APP: ' + (err && err.message ? err.message : 'error'), 'error');
    });
}

async function handleAddContact(event) {
    event.preventDefault();
    var form = event.target;
    try {
        await api('/api/contacts', { method: 'POST', body: { name: form.name.value.trim(), phone: form.phone.value.trim(), email: form.email.value.trim(), group_id: form.group_id.value || null, remark: form.remark.value, app_name: form.app_name.value.trim(), amount: form.amount.value || 0, discount_amount: form.discount_amount.value || 0, payment_link: form.payment_link.value.trim(), notes: form.notes.value.trim() } });
        hideModal(); showToast('Contacto creado exitosamente', 'success'); renderContacts(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
}

async function showEditContactModal(id, onDone) {
    try {
        var contactData = await api('/api/contacts?contact_id=' + encodeURIComponent(id));
        var groupsData = await api('/api/groups');
        var appsData = await api('/api/apps');
        var contact = contactData.contacts.find(function(c) { return c.id === id; });
        if (!contact) return showToast('Contacto no encontrado', 'error');
        var groupOpts = groupsData.groups.map(function(g) { return '<option value="' + g.id + '"' + (contact.group_id == g.id ? ' selected' : '') + '>' + escapeHtml(g.name) + '</option>'; }).join('');
        var remarkOpts = ['No contactable', 'Promesa de pago', 'Dispuesto a pagar sin fondos', 'No dispuesto a pagar'].map(function(r) { return '<option value="' + r + '"' + (contact.remark === r ? ' selected' : '') + '>' + r + '</option>'; }).join('');
        state.contactEditorDone = onDone || null;
        var fuVal = toEsDateInput(contact.next_follow_up_at);
        var fuPromiseBlock =
            '<div class="form-group" style="margin-top:4px;padding:12px 14px;background:#FFFBEB;border:1px solid #FDE68A;border-radius:10px;">' +
            '<label style="font-weight:600;color:#92400E;">Promesa de proximo seguimiento</label>' +
            '<div class="form-row" style="display:grid;grid-template-columns:1fr;gap:10px;margin-top:6px;">' +
            '<input type="text" name="next_follow_up_at" value="' + escapeHtml(fuVal) + '" placeholder="DD/MM/AAAA" title="Fecha (tiempo opcional) en formato espanol: DD/MM/AAAA o DD/MM/AAAA HH:MM. Dejar vacio para quitar la promesa.">' +
            '<input type="text" name="follow_up_note" value="' + escapeHtml(contact.follow_up_note || '') + '" placeholder="Nota de la promesa (opcional)" maxlength="500">' +
            '</div><div style="font-size:12px;color:#B45309;margin-top:6px;">Solo fecha (ej. 01/10/2026) o fecha y hora (ej. 01/10/2026 15:30); la hora es opcional.</div></div>';
        showModal('Editar Contacto', '<form onsubmit="handleEditContact(event, ' + id + ')"><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Nombre *</label><input type="text" name="name" value="' + escapeHtml(contact.name) + '" required></div><div class="form-group"><label>Telefono *</label><input type="text" name="phone" value="' + escapeHtml(contact.phone) + '" required></div></div><div class="form-group"><label>Correo electronico</label><input type="email" name="email" value="' + escapeHtml(contact.email || '') + '" placeholder="cliente@correo.com"></div><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Grupo</label><select name="group_id"><option value="">Sin grupo</option>' + groupOpts + '</select></div><div class="form-group"><label>Nota</label><select name="remark"><option value="">Sin nota</option>' + remarkOpts + '</select></div></div><div class="form-group"><label>APP</label><input type="hidden" name="app_name"></div><div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;"><div class="form-group"><label>Monto</label><input type="number" name="amount" step="0.01" min="0" value="' + escapeHtml(contact.amount != null ? String(Number(contact.amount)) : '') + '"></div><div class="form-group"><label>Monto de descuento</label><input type="number" name="discount_amount" step="0.01" min="0" value="' + escapeHtml(contact.discount_amount != null ? String(Number(contact.discount_amount)) : '') + '"></div></div><div class="form-group"><label>Link de pago</label><input type="text" name="payment_link" value="' + escapeHtml(contact.payment_link || '') + '" placeholder="Ej: liga.com/pago"></div>' + fuPromiseBlock + '<div class="form-group" style="margin-top:12px;"><label>Observaciones</label><textarea name="notes" rows="3">' + escapeHtml(contact.notes || '') + '</textarea></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Actualizar</button></div></form>');
        bindContactAppSearch(appsData.apps, contact.app_name || '');
    } catch (err) { showToast(err.message, 'error'); }
}

async function handleEditContact(event, id) {
    event.preventDefault();
    var form = event.target;
    try {
        await api('/api/contacts/' + id, { method: 'PUT', body: { name: form.name.value.trim(), phone: form.phone.value.trim(), email: form.email.value.trim(), group_id: form.group_id.value || null, remark: form.remark.value, app_name: form.app_name.value.trim(), amount: form.amount.value || 0, discount_amount: form.discount_amount.value || 0, payment_link: form.payment_link.value.trim(), next_follow_up_at: form.next_follow_up_at.value || '', follow_up_note: form.follow_up_note.value.trim(), notes: form.notes.value.trim() } });
        hideModal();
        var done = state.contactEditorDone; state.contactEditorDone = null;
        if (typeof done === 'function') { done(); return; }
        showToast('Contacto actualizado', 'success'); renderContacts(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
}

async function deleteContact(id, onDone) {
    if (!panelConfirm('Esta seguro de eliminar este contacto?')) return;
    try { await api('/api/contacts/' + id, { method: 'DELETE' }); showToast('Contacto eliminado', 'success'); if (typeof onDone === 'function') { onDone(); return; } renderContacts(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

function showImportModal() {
    api('/api/groups').then(function(data) {
        var opts = data.groups.map(function(g) { return '<option value="' + g.id + '">' + escapeHtml(g.name) + '</option>'; }).join('');
        var templateBox = '' +
            '<a href="/api/contacts/template-xlsx" download="plantilla_contactos.xlsx" ' +
            'style="display:flex;align-items:center;gap:12px;padding:12px 14px;margin-bottom:8px;' +
            'background:#EFF6FF;border:1px solid #BFDBFE;border-radius:10px;text-decoration:none;' +
            'transition:background .15s ease;" onmouseover="this.style.background=\'#DBEAFE\'" onmouseout="this.style.background=\'#EFF6FF\'">' +
            '<span style="display:inline-flex;align-items:center;justify-content:center;width:36px;height:36px;' +
            'border-radius:8px;background:#059669;color:#fff;flex-shrink:0;">' +
            '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' +
            '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>' +
            '<polyline points="14 2 14 8 20 8"></polyline><line x1="8" y1="13" x2="16" y2="13"></line><line x1="8" y1="17" x2="16" y2="17"></line></svg>' +
            '</span>' +
            '<span style="flex:1;line-height:1.3;">' +
            '<span style="display:block;font-size:14px;font-weight:600;color:#1E293B;">Descargar plantilla Excel (.xlsx)</span>' +
            '<span style="display:block;font-size:12px;color:#64748B;margin-top:2px;">Las columnas Grupo, Nota y APP tienen lista desplegable</span>' +
            '</span>' +
            '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#059669" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><polyline points="9 18 15 12 9 6"></polyline></svg>' +
            '</a>' +
            '<a href="/api/contacts/template" download="plantilla_contactos.csv" ' +
            'style="display:flex;align-items:center;gap:12px;padding:12px 14px;margin-bottom:16px;' +
            'background:#EFF6FF;border:1px solid #BFDBFE;border-radius:10px;text-decoration:none;' +
            'transition:background .15s ease;" onmouseover="this.style.background=\'#DBEAFE\'" onmouseout="this.style.background=\'#EFF6FF\'">' +
            '<span style="display:inline-flex;align-items:center;justify-content:center;width:36px;height:36px;' +
            'border-radius:8px;background:#2563EB;color:#fff;flex-shrink:0;">' +
            '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' +
            '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>' +
            '<polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>' +
            '</span>' +
            '<span style="flex:1;line-height:1.3;">' +
            '<span style="display:block;font-size:14px;font-weight:600;color:#1E293B;">Descargar plantilla CSV</span>' +
            '<span style="display:block;font-size:12px;color:#64748B;margin-top:2px;">Columnas: name, phone, email, notes, remark, app_name, amount, discount_amount, payment_link, group</span>' +
            '</span>' +
            '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#2563EB" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><polyline points="9 18 15 12 9 6"></polyline></svg>' +
            '</a>';
        var deviceContactsBox = '';
        if (isContactPickerSupported()) {
            deviceContactsBox =
                '<button type="button" onclick="importDeviceContacts()" ' +
                'style="display:flex;align-items:center;gap:12px;width:100%;padding:12px 14px;margin-bottom:12px;' +
                'background:#ECFDF5;border:1px solid #A7F3D0;border-radius:10px;cursor:pointer;text-align:left;' +
                'transition:background .15s ease;" onmouseover="this.style.background=\'#D1FAE5\'" onmouseout="this.style.background=\'#ECFDF5\'">' +
                '<span style="display:inline-flex;align-items:center;justify-content:center;width:36px;height:36px;' +
                'border-radius:8px;background:#10B981;color:#fff;flex-shrink:0;">' +
                '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">' +
                '<path d="M22 16.92v3a2 2 0 0 1-2.18 2 19.79 19.79 0 0 1-8.63-3.07 19.5 19.5 0 0 1-6-6 19.79 19.79 0 0 1-3.07-8.67A2 2 0 0 1 4.11 2h3a2 2 0 0 1 2 1.72c.127.96.361 1.903.7 2.81a2 2 0 0 1-.45 2.11L8.09 9.91a16 16 0 0 0 6 6l1.27-1.27a2 2 0 0 1 2.11-.45c.907.339 1.85.573 2.81.7A2 2 0 0 1 22 16.92z"></path></svg>' +
                '</span>' +
                '<span style="flex:1;line-height:1.3;">' +
                '<span style="display:block;font-size:14px;font-weight:600;color:#065F46;">Importar contactos del telefono</span>' +
                '<span style="display:block;font-size:12px;color:#047857;margin-top:2px;">Selecciona contactos de tu agenda</span>' +
                '</span>' +
                '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="#059669" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="flex-shrink:0;"><polyline points="9 18 15 12 9 6"></polyline></svg>' +
                '</button>';
        }
        showModal('Importar Contactos', deviceContactsBox + templateBox + '<p class="text-secondary mb-4" style="font-size:13px;">El archivo debe tener las columnas: <strong>name, phone, email, notes, remark, app_name, amount, discount_amount, payment_link, group</strong> (todas excepto name y phone son opcionales). Se aceptan CSV y Excel (.xlsx).</p><p class="text-secondary mb-4" style="font-size:12px;">Valores de <strong>remark</strong>: No contactable | Promesa de pago | Dispuesto a pagar sin fondos | No dispuesto a pagar. En la plantilla Excel, las columnas <strong>group, remark y app_name</strong> tienen lista desplegable.</p><form id="import-form" onsubmit="handleImport(event)"><div class="form-group"><label>Grupo destino (opcional)</label><select name="group_id"><option value="">Sin grupo</option>' + opts + '</select></div><div class="form-group"><label>Archivo CSV o Excel</label><label class="file-input-wrap"><input type="file" name="file" accept=".csv,.xlsx" required onchange="document.getElementById(\'import-file-name\').textContent = this.files.length ? this.files[0].name : \'Ningun archivo seleccionado\'"><span class="file-input-btn"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="17 8 12 3 7 8"></polyline><line x1="12" y1="3" x2="12" y2="15"></line></svg> Seleccionar archivo</span><span class="file-input-name" id="import-file-name">Ningun archivo seleccionado</span></label></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Importar</button></div></form>');
    });
}

// ============================================================
// Device contacts (Web Contact Picker / Capacitor native bridge)
// ============================================================
function isContactPickerSupported() {
    return !!(
        window.MobileNative ||
        (navigator.contacts && navigator.contacts.select)
    );
}

async function pickDeviceContacts() {
    if (window.MobileNative && typeof window.MobileNative.getContacts === 'function') {
        return await window.MobileNative.getContacts();
    }
    var props = ['name', 'tel'];
    if (navigator.contacts && navigator.contacts.getProperties) {
        var available = navigator.contacts.getProperties();
        props = available.filter(function(p) { return ['name','tel'].indexOf(p) !== -1; });
    }
    var selected = await navigator.contacts.select(props, { multiple: true });
    return selected.map(function(c) {
        var name = Array.isArray(c.name) ? (c.name[0] || '') : (c.name || '');
        var tels = Array.isArray(c.tel) ? c.tel : (c.tel ? [c.tel] : []);
        var phone = (tels.find(function(t) {
            return t && t.replace(/\D/g,'').length >= 7;
        }) || tels[0] || '').replace(/[\s\-()]/g,'');
        return { name: name, phone: phone, notes: '' };
    }).filter(function(r) { return r.name && r.phone; });
}
async function importDeviceContacts() {
    try {
        var contacts = await pickDeviceContacts();
        if (!contacts || !contacts.length) return;
        var rows = contacts.map(function(c) {
            var name = Array.isArray(c.name) ? (c.name[0] || '') : (c.name || '');
            var tels = Array.isArray(c.phones) ? c.phones : (c.phone ? [c.phone] : []);
            var phone = (tels.find(function(t) {
                return String(t).replace(/\D/g,'').length >= 7;
            }) || tels[0] || '').toString().replace(/[\s\-()]/g,'');
            return {
                name: String(name || c.displayName || phone).trim(),
                phone: phone,
                notes: c.notes || ''
            };
        }).filter(function(r) { return r.name && r.phone; });
        if (!rows.length) { showToast('No se obtuvieron contactos con nombre y telefono validos', 'error'); return; }
        var groupEl = document.getElementById('import-form') && document.getElementById('import-form').group_id;
        var groupId = groupEl ? groupEl.value : '';
        if (!panelConfirm('Se importaran ' + rows.length + ' contacto(s) del telefono. Continuar?')) return;
        var result = await api('/api/contacts/import-device', {
            method: 'POST',
            body: { contacts: rows, group_id: groupId || null, remark: 'Contacto del telefono' }
        });
        hideModal();
        var created = result.created || 0;
        var skipped = result.skipped || 0;
        showToast(created + ' contacto(s) importado(s)' + (skipped ? ', ' + skipped + ' omitido(s)' : ''), created ? 'success' : 'warning');
        renderContacts(document.getElementById('page-content'));
    } catch (err) {
        if (err && (err.name === 'SecurityError' || /denegad|cancel|cancelled/i.test(err.message || ''))) return;
        showToast('No se pudo acceder a los contactos: ' + (err && err.message ? err.message : 'error'), 'error');
    }
}

async function handleImport(event) {
    event.preventDefault();
    var form = event.target;
    var formData = new FormData(form);
    try {
        var data = await api('/api/contacts/import', { method: 'POST', body: formData });
        hideModal();
        var msg = data.imported + ' contacto(s) importado(s)';
        if (data.errors && data.errors.length) msg += '. ' + data.errors.length + ' error(es)';
        showToast(msg, 'success'); renderContacts(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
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

// ============================================================
// Groups
// ============================================================
async function renderGroups(container) {
    container.innerHTML = loadingHtml();
    try {
        var data = await api('/api/groups');
        var rows = data.groups.length === 0
            ? '<tr><td colspan="4" class="text-center text-secondary" style="padding:32px;">No hay grupos</td></tr>'
            : data.groups.map(function(g) {
                return '<tr><td><strong>' + escapeHtml(g.name) + '</strong></td><td class="text-secondary">' + escapeHtml(g.description || '-') + '</td><td><span class="badge badge-blue">' + g.contact_count + '</span></td><td><button class="btn btn-ghost btn-sm btn-icon" onclick="showEditGroupModal(' + g.id + ', \'' + escapeHtml(g.name).replace(/'/g, "\\'") + '\', \'' + escapeHtml(g.description || '').replace(/'/g, "\\'") + '\')" title="Editar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg></button><button class="btn btn-ghost btn-sm btn-icon" onclick="deleteGroup(' + g.id + ')" title="Eliminar" style="color:var(--danger);"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg></button></td></tr>';
            }).join('');
        container.innerHTML = '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Grupos de Contactos</h1><button class="btn btn-primary btn-sm" onclick="showAddGroupModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nuevo Grupo</button></div><div class="card"><div class="table-container"><table><thead><tr><th>Nombre</th><th>Descripcion</th><th>Contactos</th><th>Acciones</th></tr></thead><tbody>' + rows + '</tbody></table></div></div>';
    } catch (err) { container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
}

function showAddGroupModal() {
    showModal('Nuevo Grupo', '<form onsubmit="handleAddGroup(event)"><div class="form-group"><label>Nombre *</label><input type="text" name="name" required></div><div class="form-group"><label>Descripcion</label><textarea name="description" rows="3"></textarea></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Crear</button></div></form>');
}

async function handleAddGroup(event) {
    event.preventDefault(); var form = event.target;
    try { await api('/api/groups', { method: 'POST', body: { name: form.name.value.trim(), description: form.description.value.trim() } }); hideModal(); showToast('Grupo creado', 'success'); renderGroups(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

function showEditGroupModal(id, name, description) {
    showModal('Editar Grupo', '<form onsubmit="handleEditGroup(event, ' + id + ')"><div class="form-group"><label>Nombre *</label><input type="text" name="name" value="' + escapeHtml(name) + '" required></div><div class="form-group"><label>Descripcion</label><textarea name="description" rows="3">' + escapeHtml(description) + '</textarea></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Actualizar</button></div></form>');
}

async function handleEditGroup(event, id) {
    event.preventDefault(); var form = event.target;
    try { await api('/api/groups/' + id, { method: 'PUT', body: { name: form.name.value.trim(), description: form.description.value.trim() } }); hideModal(); showToast('Grupo actualizado', 'success'); renderGroups(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

async function deleteGroup(id) {
    if (!panelConfirm('Esta seguro de eliminar este grupo? Los contactos no se eliminaran.')) return;
    try { await api('/api/groups/' + id, { method: 'DELETE' }); showToast('Grupo eliminado', 'success'); renderGroups(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

// ============================================================
// Templates
// ============================================================
async function renderTemplates(container) {
    container.innerHTML = loadingHtml();
    const pendingView = container.firstElementChild;
    try {
        const search = state.templateSearch || '';
        var data = await api('/api/templates?search=' + encodeURIComponent(search));
        if (!pendingView?.isConnected) return;
        var rows = data.templates.length === 0
            ? '<tr><td colspan="5" class="text-center text-secondary" style="padding:32px;">No hay plantillas</td></tr>'
            : data.templates.map(function(t) {
                var safeContent = escapeHtml(t.content).replace(/'/g, '&#39;').replace(/"/g, '&quot;');
                return '<tr><td><strong>' + escapeHtml(t.name) + '</strong></td><td><span class="badge badge-gray">' + escapeHtml(t.category) + '</span></td><td class="text-secondary text-sm" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">' + escapeHtml(t.content) + '</td><td class="text-secondary text-sm">' + formatDate(t.updated_at) + '</td><td><button class="btn btn-ghost btn-sm btn-icon" onclick="showEditTemplateModal(' + t.id + ')" title="Editar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg></button><button class="btn btn-ghost btn-sm btn-icon" onclick="deleteTemplate(' + t.id + ')" title="Eliminar" style="color:var(--danger);"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg></button></td></tr>';
            }).join('');
        container.innerHTML = '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Plantillas de SMS</h1><button class="btn btn-primary btn-sm" onclick="showAddTemplateModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nueva Plantilla</button></div><div class="card"><div class="card-body" style="padding-bottom:0;"><div class="toolbar"><input type="text" class="search-input" placeholder="Buscar plantillas..." id="template-search" onkeyup="handleTemplateSearch(event)"></div></div><div class="table-container"><table><thead><tr><th>Nombre</th><th>Categoria</th><th>Contenido</th><th>Actualizado</th><th>Acciones</th></tr></thead><tbody>' + rows + '</tbody></table></div></div><div class="mt-4 text-secondary text-sm"><strong>Variables disponibles:</strong> <code>{nombre}</code> - Nombre, <code>{telefono}</code> - Telefono, <code>{app_name}</code> - Nombre de APP, <code>{amount}</code> - Monto, <code>{discount}</code> - Descuento, <code>{payment_link}</code> - Link de pago</div>';
        container.querySelector('#template-search').value = search;
        // Store templates for edit
        window._templates = data.templates;
    } catch (err) { if (!pendingView?.isConnected) return; container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
}

function handleTemplateSearch(event) {
    if (event.key !== 'Enter' && event.target.value !== '') return;
    state.templateSearch = event.target.value.trim();
    renderTemplates(document.getElementById('page-content'));
}

function showAddTemplateModal() {
    showModal('Nueva Plantilla', '<form onsubmit="handleAddTemplate(event)"><div class="form-group"><label>Nombre *</label><input type="text" name="name" required placeholder="Ej: Promocion de verano"></div><div class="form-group"><label>Categoria</label><select name="category"><option value="general">General</option><option value="promocion">Promocion</option><option value="recordatorio">Recordatorio</option><option value="bienvenida">Bienvenida</option><option value="otro">Otro</option></select></div><div class="form-group"><label>Contenido *</label><textarea id="tpl-content" name="content" rows="4" required placeholder="Hola {nombre}, te informamos que..."></textarea><div class="var-chips">' + variableChips('tpl-content') + '</div></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Crear</button></div></form>');
}

async function handleAddTemplate(event) {
    event.preventDefault(); var form = event.target;
    try { await api('/api/templates', { method: 'POST', body: { name: form.name.value.trim(), content: form.content.value.trim(), category: form.category.value } }); hideModal(); showToast('Plantilla creada', 'success'); renderTemplates(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

function showEditTemplateModal(id) {
    var t = (window._templates || []).find(function(tpl) { return tpl.id === id; });
    if (!t) return;
    showModal('Editar Plantilla', '<form onsubmit="handleEditTemplate(event, ' + id + ')"><div class="form-group"><label>Nombre *</label><input type="text" name="name" value="' + escapeHtml(t.name) + '" required></div><div class="form-group"><label>Categoria</label><select name="category"><option value="general"' + (t.category==='general'?' selected':'') + '>General</option><option value="promocion"' + (t.category==='promocion'?' selected':'') + '>Promocion</option><option value="recordatorio"' + (t.category==='recordatorio'?' selected':'') + '>Recordatorio</option><option value="bienvenida"' + (t.category==='bienvenida'?' selected':'') + '>Bienvenida</option><option value="otro"' + (t.category==='otro'?' selected':'') + '>Otro</option></select></div><div class="form-group"><label>Contenido *</label><textarea id="tpl-content" name="content" rows="4" required>' + escapeHtml(t.content) + '</textarea><div class="var-chips">' + variableChips('tpl-content') + '</div></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Actualizar</button></div></form>');
}

async function handleEditTemplate(event, id) {
    event.preventDefault(); var form = event.target;
    try { await api('/api/templates/' + id, { method: 'PUT', body: { name: form.name.value.trim(), content: form.content.value.trim(), category: form.category.value } }); hideModal(); showToast('Plantilla actualizada', 'success'); renderTemplates(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

async function deleteTemplate(id) {
    if (!panelConfirm('Esta seguro de eliminar esta plantilla?')) return;
    try { await api('/api/templates/' + id, { method: 'DELETE' }); showToast('Plantilla eliminada', 'success'); renderTemplates(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

// ============================================================
// Send SMS
// ============================================================
function smsDialPrefix() {
    return state.user?.team_country_code || '';
}

async function renderSendSMS(container) {
    state.sendPhones = [];
    state.groupPhones = [];
    state.sendMode = 'manual';
    try {
        var results = await Promise.all([api('/api/groups'), api('/api/templates'), refreshMyQuota()]);
        var groupsData = results[0];
        var templatesData = results[1];
        window._sendTemplates = templatesData.templates;
        var groupOpts = groupsData.groups.map(function(g) { return '<option value="' + g.id + '">' + escapeHtml(g.name) + ' (' + g.contact_count + ' contactos)</option>'; }).join('');
        var templateOpts = templatesData.templates.map(function(t) { return '<option value="' + t.id + '">' + escapeHtml(t.name) + '</option>'; }).join('');
        window._sendTemplates = templatesData.templates;

        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Enviar SMS</h1>' +
            '<div class="card"><div class="card-body">' +
                '<div id="sms-quota-banner"></div>' +
                '<div class="send-options"><button class="tab active" onclick="switchSendMode(\'manual\', this)">Manual</button><button class="tab" onclick="switchSendMode(\'contacts\', this)">Seleccionar Contactos</button><button class="tab" onclick="switchSendMode(\'group\', this)">Por Grupo</button></div>' +
                '<div id="send-manual" class="form-group"><label>Numeros de telefono</label> <strong>' + escapeHtml(smsDialPrefix()) + '</strong>' +
                    '<form class="phone-add-row" onsubmit="commitPhoneInput(); return false;">' +
                      '<input type="text" id="phone-input" inputmode="tel" enterkeyhint="done" placeholder="Escriba un numero y toque Agregar" autocomplete="off" onkeydown="handlePhoneInput(event)" oninput="onPhoneTyping(event)" onblur="schedulePhoneCommit()">' +
                      '<button type="submit" class="btn btn-primary btn-sm" id="phone-add-btn">Agregar</button>' +
                    '</form>' +
                    '<div class="phone-tags" id="phone-tags"></div>' +
                    '<small class="text-secondary">Toque Agregar o Enter para confirmar; puede separar varios con coma.</small>' +
                '</div>' +
                '<div id="send-contacts" class="form-group" style="display:none;"><label>Seleccionar contactos</label><div id="contacts-select-list" class="contact-select-list"></div></div>' +
                '<div id="send-group" class="form-group" style="display:none;"><label>Seleccionar grupo</label><select id="send-group-select" onchange="loadGroupContacts(this.value)"><option value="">-- Seleccione un grupo --</option>' + groupOpts + '</select><div id="group-contacts-preview" class="mt-2"></div></div>' +
                '<div class="form-group mt-4"><label>Plantilla (opcional)</label><select id="send-template" onchange="loadTemplateContent(this.value)"><option value="">-- Escribir mensaje personalizado --</option>' + templateOpts + '</select></div>' +
                '<div class="form-group"><label>Mensaje * <span class="text-secondary" style="font-weight:400;font-size:12px;">(max. 140 caracteres, sin tildes ni simbolos espanoles: se convierten automaticamente)</span></label><textarea id="send-content" rows="4" maxlength="140" placeholder="Escriba su mensaje aqui..." oninput="onSendContentInput()"></textarea><div class="var-chips">' + variableChips('send-content') + '</div><div id="sms-counter" style="font-size:12px;color:#64748B;margin-top:4px;text-align:right;"><span id="sms-char-count">0</span>/140</div></div>' +
                '<div class="preview-box" id="send-preview" style="display:none;"><div class="preview-label">Vista previa</div><div class="preview-content" id="preview-text"></div></div>' +
                '<div class="flex gap-2 mt-4"><button class="btn btn-primary" id="btn-send-sms" onclick="handleSendSMS()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"></line><polygon points="22 2 15 22 11 13 2 9 22 2"></polygon></svg> Enviar SMS</button><button class="btn btn-secondary" onclick="showSendPreviewModal()">Vista Previa</button></div>' +
            '</div></div>';
        loadContactsForSelection();
        refreshSmsQuotaUI();
    } catch (err) { container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
}

function refreshSmsQuotaUI() {
    const field = document.getElementById('send-content');
    if (!field || !state.user || smsSending) return;
    applyQuotaUI('sms', 'sms-quota-banner', 'btn-send-sms', smsQuotaDelta(getSendPhones(), field.value.trim()));
}

function switchSendMode(mode, btn) {
    state.sendMode = mode;
    document.querySelectorAll('.send-options .tab').forEach(function(t) { t.classList.remove('active'); });
    btn.classList.add('active');
    document.getElementById('send-manual').style.display = mode === 'manual' ? 'block' : 'none';
    document.getElementById('send-contacts').style.display = mode === 'contacts' ? 'block' : 'none';
    document.getElementById('send-group').style.display = mode === 'group' ? 'block' : 'none';
    refreshSmsQuotaUI();
}

let phoneCommitTimer = null;
function handlePhoneInput(event) {
    if (event.key === 'Enter' || event.key === ',' || event.key === '，') {
        event.preventDefault();
        commitPhoneInput();
    }
}
function onPhoneTyping(event) {
    // When the user types a comma/semicolon, commit immediately
    var v = event.target.value;
    if (/[,;，；]/.test(v)) {
        commitPhoneInput();
        return;
    }
}
function schedulePhoneCommit() {
    // On mobile, some IMEs do not fire Enter reliably; if the field loses
    // focus while it still holds a number, we keep it ready but do NOT
    // auto-commit (the user might be tapping elsewhere intentionally).
    if (phoneCommitTimer) clearTimeout(phoneCommitTimer);
}
function commitPhoneInput() {
    var input = document.getElementById('phone-input');
    if (!input) return;
    var raw = (input.value || '').trim();
    if (!raw) return;
    // Support multiple numbers separated by comma/semicolon
    state.sendPhones.push(...raw.split(/[,;，；\r\n]+/).map(s=>s.trim()).filter(Boolean));
    input.value = '';
    renderPhoneTags();
    refreshSmsQuotaUI();
}
function renderPhoneTags() {
    var container = document.getElementById('phone-tags');
    if (!container) return;
    container.innerHTML = '';
    state.sendPhones.forEach(function(phone, i) {
        var tag = document.createElement('span');
        tag.className = 'phone-tag';
        tag.innerHTML = escapeHtml(phone) + ' <button type="button" onclick="removePhone(' + i + ')" aria-label="Quitar">&times;</button>';
        container.appendChild(tag);
    });
}
function removePhone(index) {
    state.sendPhones.splice(index, 1);
    renderPhoneTags();
    refreshSmsQuotaUI();
}

async function loadContactsForSelection() {
    try {
        var list = document.getElementById('contacts-select-list');
        var data = await api('/api/contacts?picker=sms');
        if (list?.isConnected) {
            list.innerHTML = data.contacts.length === 0
                ? '<div class="text-center text-secondary" style="padding:20px;">No hay contactos</div>'
                : data.contacts.map(function(c) { return '<label class="contact-select-item"><input type="checkbox" value="' + escapeHtml(c.phone) + '" data-id="' + c.id + '" data-name="' + escapeHtml(c.name) + '" onchange="updateSelectedContacts()"><span><strong>' + escapeHtml(c.name) + '</strong> - ' + escapeHtml(c.phone) + '</span></label>'; }).join('');
        }
    } catch (e) {}
}

function updateSelectedContacts() {
    refreshSmsQuotaUI();
}

let groupRequest = 0;
async function loadGroupContacts(groupId) {
    var preview = document.getElementById('group-contacts-preview');
    const version = ++groupRequest;
    state.groupPhones = [];
    preview.textContent = '';
    refreshSmsQuotaUI();
    if (!groupId) return;
    try {
        var data = await api('/api/contacts?picker=sms&group_id=' + encodeURIComponent(groupId));
        if (!preview.isConnected || version !== groupRequest) return;
        state.groupContactIds = data.contacts.map(c=>c.id);
        state.groupPhones = data.contacts.map(function(c) { return c.phone; });
        preview.innerHTML = '<span class="badge badge-blue">' + data.contacts.length + ' contactos seleccionados</span>';
        refreshSmsQuotaUI();
    } catch (err) { if (version !== groupRequest) return; preview.innerHTML = '<span class="text-secondary">' + escapeHtml(err.message) + '</span>'; }
}

function loadTemplateContent(templateId) {
    var select = document.getElementById('send-template');
    var t = (window._sendTemplates || []).find(function(tpl) { return tpl.id == templateId; });
    if (t) {
        var ta = document.getElementById('send-content');
        ta.value = normalizeSmsText(t.content).slice(0, SMS_MAX_LEN);
        onSendContentInput();
    }
}

// Enforce SMS rules (GSM-only, 140 chars) on every keystroke, then refresh
// the character counter and preview.
function onSendContentInput() {
    var ta = document.getElementById('send-content');
    if (!ta) return;
    applySmsInputRules(ta);
    var cc = document.getElementById('sms-char-count');
    if (cc) cc.textContent = ta.value.length;
    updatePreview();
}

function updatePreview() {
    refreshSmsQuotaUI();
    var content = document.getElementById('send-content').value;
    var preview = document.getElementById('send-preview');
    var previewText = document.getElementById('preview-text');
    if (content) {
        preview.style.display = 'block';
        // {payment_link} se convierte automaticamente en un enlace corto al
        // enviar (ej. https://tudominio.com/l/xY3kPq8a); en la vista previa se
        // muestra un enlace corto de ejemplo, no la URL larga original.
        var hasLink = /{payment_link}/i.test(content);
        previewText.textContent = content.replace(/{nombre}/g, 'Juan').replace(/{telefono}/g, '+34 600 000 000').replace(/{app_name}/g, 'App Demo').replace(/{amount}/g, '150.00').replace(/{discount}/g, '20.00').replace(/{payment_link}/gi, 'https://tudominio.com/l/aB3kPq9Z');
        previewText.dataset.linkShortened = hasLink ? '1' : '';
        var hint = document.getElementById('preview-shortlink-hint');
        if (hasLink) {
            if (!hint) {
                hint = document.createElement('div');
                hint.id = 'preview-shortlink-hint';
                hint.style.cssText = 'font-size:12px;color:#2563EB;margin-top:6px;';
                hint.innerHTML = '\u2139\uFE0F El enlace de pago se acorta automaticamente en el SMS (tudominio.com/l/codigo) para ahorrar caracteres.';
                if (previewText.parentNode) previewText.parentNode.appendChild(hint);
            }
            hint.style.display = 'block';
        } else if (hint) {
            hint.style.display = 'none';
        }
        // Check charset and billing info
        checkCharsetInfo(content);
    } else { preview.style.display = 'none'; }
}

// Commercial billing rule (independent of the carrier's low-level charset):
// Chinese / Spanish (and Chinese-mixed) -> 70 chars per SMS, long parts 67;
// English / Indonesian / other Latin -> 160 chars per SMS, long parts 153.
// Billing language rule (per product owner): the 70-char rate applies ONLY when
// the message contains Spanish-specific marks (accented vowels, diaeresis,
// n-tilde, inverted ?/!) or CJK characters. Plain-ASCII Spanish is ordinary
// Latin at 160 chars/SMS. Rated on the ORIGINAL text before accent stripping.
const SMS_CJK_RE = /[㐀-鿿豈-﫿　-〿＀-￯]/;
const SMS_SPANISH_ACCENT_RE = /[áéíóúüñ¿¡ÁÉÍÓÚÜÑ]/;

function smsBillingClass(content) {
  var s = String(content == null ? '' : content);
  if (!s) return 'latin';
  // Compose decomposed (NFD) accents so mobile keyboards/paste are detected.
  if (s.normalize) s = s.normalize('NFC');
  if (SMS_CJK_RE.test(s)) return 'cjk';
  if (SMS_SPANISH_ACCENT_RE.test(s)) return 'spanish';
  return 'latin';
}

// Local-only billing calculator. Never calls the provider charset endpoint
// while typing (that endpoint is billable/rate-limited and was the source of
// repeated outbound requests). Billing class and length use the normalized text that
// actually goes out, matching the server.
function localSmsParts(content) {
  var raw = String(content == null ? '' : content);
  var normalized = normalizeSmsText(raw);
  var cls = smsBillingClass(normalized);
  var len = normalized.length;
  if (cls === 'latin') {
    if (len <= 160) return { charset: 'GSM', billing_class: 'latin', lang: 'Latin / ingles', char_count: len, single: 160, parts: len === 0 ? 1 : 1 };
    return { charset: 'GSM', billing_class: 'latin', lang: 'Latin / ingles', char_count: len, single: 153, parts: Math.ceil(len / 153) };
  }
  var lang = cls === 'cjk' ? 'Chino / mixto' : 'Espanol con acentos/n';
  var charset = cls === 'cjk' ? 'UCS2' : 'GSM';
  if (len <= 70) return { charset: charset, billing_class: cls, lang: lang, char_count: len, single: 70, parts: len === 0 ? 1 : 1 };
  return { charset: charset, billing_class: cls, lang: lang, char_count: len, single: 67, parts: Math.ceil(len / 67) };
}

function checkCharsetInfo(content) {
    var infoEl = document.getElementById('charset-info');
    if (!infoEl) {
        infoEl = document.createElement('div');
        infoEl.id = 'charset-info';
        infoEl.style.cssText = 'font-size:12px;color:#64748B;margin-top:4px;padding:6px 10px;background:#F8FAFC;border-radius:6px;';
        var textarea = document.getElementById('send-content');
        if (textarea && textarea.parentNode) {
            textarea.parentNode.insertBefore(infoEl, textarea.nextSibling);
        }
    }
    var data = localSmsParts(content);
    infoEl.innerHTML = 'Tarifa: <strong>' + data.lang + ' (' + (data.billing_class === 'latin' ? '160' : '70') + '/SMS)</strong> | Caracteres: ' + data.char_count + '/' + data.single + ' | Partes: <strong>' + data.parts + '</strong> SMS';
}

// The API is the sole numbering authority. Retain raw rows until reviewed.
function smsText(es, zh) {
    return document.documentElement.lang.startsWith('zh') ? zh : es;
}

function smsIssuesCsv(rows, labels) {
    function cell(value) {
        let text = String(value ?? '');
        if (/^\s*[=+@\-\t\r]/.test(text)) text = "'" + text;
        return '"' + text.replace(/"/g, '""') + '"';
    }
    const lines = [['#',smsText('Original','原号码'),smsText('Destino','修正号码'),smsText('Motivo','原因')]];
    rows.forEach((r,i) => { if (r.error) lines.push([i+1,r.raw,r.number,labels[r.error]]); });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob(['\uFEFF'+lines.map(row=>row.map(cell).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}));
    a.download = 'sms-revision.csv';
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
}

async function reviewSms(phones, content, ids, previewOnly=false) {
    const tr = smsText;
    const labels = {
        empty:tr('Mensaje vacío después de sustituir variables','模板替换后内容为空'),
        length:tr('Longitud incorrecta','长度错误'), format:tr('Formato incorrecto','格式错误'),
        country:tr('Otro país','国家不匹配') + ' ' + smsDialPrefix(), mobile:tr('Revise el móvil','请核对手机格式'),
        route:tr('Sin ruta','无授权线路'), duplicate:tr('Duplicado','重复号码'),
        choose:tr('Elija el contacto','请选择联系人'), contact:tr('Contacto no válido','联系人不匹配')
    };
    const user = state.user;
    const draft = phones.map((raw,i)=>({raw,contact_id:ids?.[i] ?? null}));
    const dialog = document.createElement('dialog');
    dialog.className = 'sms-check';
    dialog.setAttribute('aria-label',tr('Revisión de SMS','短信发送核对'));
    document.body.appendChild(dialog);
    dialog.showModal();
    let accepted = null;
    const closed = new Promise(resolve=>dialog.onclose=()=>{dialog.remove();resolve(accepted);});
    async function check() {
        const body = {phones:draft.map(r=>r.raw), contact_ids:draft.map(r=>r.contact_id),
            content, preview:true, expected_country:user.role!=='admin'?user.sms_country:undefined};
        dialog.innerHTML = '<p>'+tr('Revisando…','正在核对…')+'</p>';
        try {
            let report = await api('/api/sms/send',{method:'POST',body});
            const valid = report.rows.filter(r=>!r.error);
            const numbers = valid.map(r=>r.number);
            const previous = savedSmsRef(smsPayloadKey(numbers,content)) || savedSmsRef(smsPayloadKey(numbers,content,true));
            if (previous) report = await api('/api/sms/send',{method:'POST', body:{...body,client_ref:previous}});
            if (!dialog.open) return;
            const rows = report.rows;
            const issues = rows.length - report.valid;
            const fixed = rows.filter(r=>!r.error && r.raw!==r.number).length;
            const budget = report.remaining === null ? tr('Sin límite','不限') : report.remaining+' → '+report.after;
            const allowed = report.ready && (report.required || (previous && report.valid)) && (report.remaining===null || report.required<=report.remaining);
            const titles = [tr('Original','原号码'),tr('Destino','标准号码'),tr('Estado / contacto','状态 / 联系人'),tr('Segmentos','计费段数')];
            dialog.innerHTML = '<h2>'+tr('Revisión de SMS','短信发送核对')+' · '+escapeHtml(report.country.toUpperCase())+'</h2>'+
                '<p>'+tr('Total','总数')+' '+rows.length+' · '+tr('Corregidos','已修正')+' '+fixed+' · '+tr('Excluidos','排除')+' '+issues+
                ' · '+tr('Para enviar','待发送')+' '+report.required+' · '+titles[3]+' '+report.segments+
                (report.estimated_cost==null?'':' · '+tr('Estimación','预计')+' USD '+report.estimated_cost)+'</p>'+
                '<p>'+tr('Cupo disponible','可用额度')+' '+budget+' '+(!report.ready?tr('Canal no disponible','通道不可用'):!allowed?tr('Revise la selección o el cupo','请核对号码和额度'):'')+'</p>'+
                '<div class="sms-check-list"><table><thead><tr>'+titles.map(t=>'<th>'+t+'</th>').join('')+'</tr></thead><tbody></tbody></table></div>'+
                '<footer><button class="btn btn-secondary" data-action="close">'+tr('Cancelar','取消')+'</button>'+
                '<button class="btn btn-secondary" data-action="export">'+tr('CSV de errores','导出异常 CSV')+'</button>'+
                '<button class="btn btn-secondary" data-action="review">'+tr('Revisar de nuevo','重新核对')+'</button>'+
                '<button class="btn btn-primary" data-action="send">'+(previous && !report.required ? tr('Ver estado','核实状态') : tr('Enviar solo válidos','仅提交有效号码'))+' ('+report.required+')</button></footer>';
            const action = k=>dialog.querySelector('[data-action="'+k+'"]');
            const send = action('send');
            send.disabled = !allowed;
            send.hidden = previewOnly;
            if (previewOnly) send.remove();
            action('close').onclick=()=>dialog.close();
            action('review').onclick=check;
            action('export').disabled=!issues || report.export_allowed===false;
            action('export').onclick=()=>smsIssuesCsv(rows,labels);
            const tbody = dialog.querySelector('tbody');
            rows.forEach((r,i)=>{
                const line = tbody.insertRow();
                const input = document.createElement('input');
                input.value = r.raw;
                input.setAttribute('aria-label',titles[0]+' '+(i+1));
                input.oninput=()=>{draft[i]={raw:input.value.trim(),contact_id:null};send.disabled=true;action('export').disabled=true;};
                line.insertCell().append(input);
                line.insertCell().textContent=r.number || '—';
                const status = line.insertCell();
                status.textContent=r.skipped ? tr('Sin reenvío','不重复发送') : labels[r.error] || (r.raw===r.number?'OK':tr('Corregido','已修正'))+(r.contact_id?' #'+r.contact_id:'');
                if (r.error) status.style.color='#ae4018';
                if (r.options) {
                    const pick=document.createElement('select');
                    pick.add(new Option(labels.choose,''));
                    r.options.forEach(o=>pick.add(new Option('#'+o.id+' '+o.name+' '+(o.app||''),o.id)));
                    pick.onchange=()=>{
                        rows.forEach((other,j)=>{
                            if (other.number===r.number && draft[j].raw===other.raw)
                                draft[j].contact_id=j===i ? Number(pick.value)||null : null;
                        });
                        send.disabled=true;
                        action('export').disabled=true;
                    };
                    status.replaceChildren(pick);
                }
                if (r.message) {
                    const details=document.createElement('details');
                    const summary=document.createElement('summary');
                    summary.textContent=tr('Ver mensaje','查看短信');
                    const text=document.createElement('div');
                    text.style.overflowWrap='anywhere';
                    text.setAttribute('translate','no');
                    text.textContent=r.message;
                    details.append(summary,text);
                    status.append(details);
                }
                line.insertCell().textContent=r.segments ?? '—';
            });
            send.onclick=()=>{
                if (send.disabled || state.user!==user) return;
                accepted={numbers,ids:valid.map(r=>r.contact_id),review:report.review};
                dialog.close();
            };
        } catch(e) {
            dialog.textContent=e.message;
            const close=document.createElement('button');
            close.className='btn btn-secondary';
            close.textContent=tr('Cerrar','关闭');
            close.onclick=()=>dialog.close();
            dialog.append(close);
        }
    }
    check();
    return closed;
}

function smsPickerIds() {
    if (state.sendMode==='contacts') return Array.from(document.querySelectorAll('#contacts-select-list input:checked'),cb=>Number(cb.dataset.id));
    if (state.sendMode==='group') return state.groupContactIds;
}

async function showSendPreviewModal() {
    commitPhoneInput();
    const content=document.getElementById('send-content').value.trim();
    if (!content || !getSendPhones().length) return showToast(smsText('Complete el envío','请先填写号码和内容'),'error');
    await reviewSms(getSendPhones(),content,smsPickerIds(),true);
}

function getSendPhones() {
    if (state.sendMode === 'manual') return state.sendPhones;
    if (state.sendMode === 'contacts') {
        return Array.from(document.querySelectorAll('#contacts-select-list input[type="checkbox"]:checked')).map(function(cb) { return cb.value; });
    }
    return state.groupPhones || [];
}


function showBatchImportModal() {
    const defaultCode = smsDialPrefix();
    const local = ({'+51':'912345678','+52':'5512345678','+54':'91123456789','+57':'3111234567'})[defaultCode];
    const example = local ? defaultCode + local + '&#10;' + local : '';
    showModal('Importar Numeros en Lote', 
        '<div class="form-group">' +
            '<label>Prefijo internacional (codigo de pais)</label>' +
            '<strong>' + escapeHtml(defaultCode) + '</strong><br>' +
            '<small class="text-secondary">Se aplicara automaticamente a numeros sin codigo de pais</small>' +
        '</div>' +
        '<div class="form-group mt-3">' +
            '<label>Archivo CSV (opcional)</label>' +
            '<input type="file" id="batch-file" accept=".csv,.txt" class="form-control">' +
            '<small class="text-secondary">Formato: una columna con encabezado "phone" o "telefono"</small>' +
        '</div>' +
        '<div class="form-group mt-3">' +
            '<label>O pegar numeros (uno por linea o separados por coma)</label>' +
            '<textarea id="batch-phones" rows="6" class="form-control" placeholder="' + example + '"></textarea>' +
        '</div>' +
        '<div class="modal-footer" style="padding:16px 0 0;">' +
            '<button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button>' +
            '<button type="button" class="btn btn-primary" onclick="handleBatchImport()">Importar</button>' +
        '</div>'
    );
}

function smsCsvPhones(text) {
    const first=text.split(/\r?\n/,1)[0];
    const delimiter=['\t',';',','].find(d=>first.includes(d)) || ',';
    let quoted=false, field='', row=[], rows=[];
    for(let i=0;i<=text.length;i++) {
        const c=text[i] ?? '\n';
        if (c==='"') {
            if(quoted && text[i+1]==='"') {field+='"';i++;}
            else quoted=!quoted;
        } else if (!quoted && (c===delimiter || c==='\n')) {
            row.push(field.trim());field='';
            if(c==='\n') {if(row.some(Boolean)) rows.push(row);row=[];}
        } else field+=c;
    }
    if(quoted || !rows.length) throw Error('CSV');
    const cols=rows[0].map((v,i)=>/^(phone|tel|tel[eé]fono|celular|m[oó]vil|手机号|电话|号码)$/i.test(v)?i:-1).filter(i=>i>=0);
    if(cols.length===1) {
        const width=rows.shift().length;
        if(rows.some(r=>r.length!==width)) throw Error('CSV');
    }
    else if(cols.length || rows.some(r=>r.length!==1) || !/^[+0-9(]/.test(rows[0][0])) throw Error('CSV');
    return rows.map(r=>r[cols[0] ?? 0] || '');
}

async function handleBatchImport() {
    const file=document.getElementById('batch-file').files[0];
    const phones=document.getElementById('batch-phones').value.split(/[\n,;，；]+/).map(x=>x.trim()).filter(Boolean);
    if(file) {
        try { phones.push(...smsCsvPhones(await file.text())); }
        catch { return showToast(smsText('Revise la columna phone o teléfono del CSV','请检查 CSV 中的号码列及表头'),'error'); }
    }
    if(!phones.length || state.sendPhones.length+phones.length>500)
        return showToast(smsText('Seleccione entre 1 y 500 filas','请选择 1 至 500 行'),'error');
    state.sendPhones.push(...phones);
    renderPhoneTags();
    refreshSmsQuotaUI();
    hideModal();
}

// Global guard so a SMS batch can only be in flight at once. Double-clicks,
// Enter-key repeats and slow networks must never trigger a second billable
// send for the same message.
var smsSending = false;

async function handleSendSMS() {
    if (smsSending) return;
    // Make sure any number still sitting in the input is committed before sending
    commitPhoneInput();
    var contentEl = document.getElementById('send-content');
    if (contentEl) { applySmsInputRules(contentEl); if (contentEl.value.length > SMS_MAX_LEN) contentEl.value = contentEl.value.slice(0, SMS_MAX_LEN); }
    var content = (contentEl ? contentEl.value : '').trim();
    var phones = getSendPhones();
    if (!content) return showToast('Escriba un mensaje', 'error');
    if (content.length > SMS_MAX_LEN) return showToast('El mensaje no puede superar los ' + SMS_MAX_LEN + ' caracteres', 'error');
    if (phones.length === 0) return showToast('Seleccione al menos un destinatario', 'error');
    var sendBtn = document.getElementById('btn-send-sms');
    smsSending = true;
    if (sendBtn) { sendBtn.disabled = true; sendBtn.style.opacity = '0.6'; sendBtn.style.cursor = 'not-allowed'; }
    try {
        const data = await submitSms(phones, content, {}, smsPickerIds());
        if (!data) return;
        showSmsSendToast(data, data.message);
        state.sendPhones = [];
        state.groupPhones = [];
        ++groupRequest;
        document.getElementById('send-group-select').value = '';
        document.getElementById('group-contacts-preview').textContent = '';
        document.querySelectorAll('#contacts-select-list input:checked').forEach(cb => cb.checked = false);
        document.getElementById('send-content').value = '';
        document.getElementById('send-template').value = '';
        document.getElementById('send-preview').style.display = 'none';
        charsetInfo = document.getElementById('charset-info');
        if (charsetInfo) charsetInfo.remove();
        renderPhoneTags();
        await refreshMyQuota();
        refreshSmsQuotaUI();
    } catch (err) { showToast(err.message, 'error'); }
    finally {
        smsSending = false;
        if (sendBtn) { sendBtn.disabled = false; sendBtn.style.opacity = ''; sendBtn.style.cursor = ''; sendBtn.dataset.busy = ''; }
        refreshSmsQuotaUI();
    }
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

// ============================================================
// Users (Admin + Team Admin)
// ============================================================
var ROLE_LABELS = { admin: 'Administrador del Sistema', team_admin: 'Administrador de Equipo', team_member: 'Miembro de Equipo' };
var ROLE_BADGE = { admin: 'badge-blue', team_admin: 'badge-green', team_member: 'badge-gray' };
var CUSTOM_ROLES_CACHE = null;
async function loadCustomRoles(force) {
    if (CUSTOM_ROLES_CACHE && !force) return CUSTOM_ROLES_CACHE;
    try {
        var data = await api('/api/role-permissions');
        CUSTOM_ROLES_CACHE = (data.roles || []).filter(function(r) { return !r.is_builtin; });
    } catch (e) { CUSTOM_ROLES_CACHE = CUSTOM_ROLES_CACHE || []; }
    return CUSTOM_ROLES_CACHE;
}
function customRolesOptionHTML(roles) {
    return roles.map(function(r) { return '<option value="' + escapeHtml(r.role) + '">' + escapeHtml(r.role_label || r.label || r.role) + '</option>'; }).join('');
}

// Team units (team_admins) for the Equipo assignment dropdown.
var TEAMS_CACHE = null;
async function loadTeams(force) {
    if (TEAMS_CACHE && !force) return TEAMS_CACHE;
    try {
        var data = await api('/api/teams');
        TEAMS_CACHE = data.teams || [];
    } catch (e) { TEAMS_CACHE = TEAMS_CACHE || []; }
    return TEAMS_CACHE;
}

// Equipo dropdown for member/custom-role accounts (admin only). selectedId is
// the currently assigned team_creator_id ('' = no team).
async function equipoSelectHtml(selectedId) {
    var teams = await loadTeams();
    var opts = '<option value="">Sin equipo</option>';
    opts += teams.map(function(t) {
        return '<option value="' + t.id + '"' + (String(selectedId || '') === String(t.id) ? ' selected' : '') + '>' + escapeHtml(t.label) + '</option>';
    }).join('');
    return '<div class="form-group" id="equipo-field-group"><label>Equipo (Administrador de equipo)</label><select name="team_creator_id" id="user-equipo-select">' + opts + '</select><small class="text-secondary">Asigna esta cuenta a un equipo. Comparte el alcance de datos de ese equipo.</small></div>';
}

async function renderUsers(container, resetFilters = false) {
    if (!state.user || state.currentPage !== 'users') return;
    if (!['admin', 'team_admin'].includes(state.user.role)) { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3><p>Solo administradores pueden ver esta seccion.</p></div>'; return; }
    clearTimeout(_userSearchTimer);
    delete container.dataset.usersQuery;
    const requestId = ++_userListRequest;
    const viewer = state.user;
    const isCurrent = () => requestId === _userListRequest && state.user === viewer && state.currentPage === 'users';
    // Keep the controls and input focus while refreshing the table.
    const filter = !resetFilters && container.querySelector('#user-role-filter');
    const search = !resetFilters && container.querySelector('#user-search');
    const tbody = filter && container.querySelector('tbody');
    function replaceRows(html, users) {
        tbody.innerHTML = html;
        window._users = users;
        container.querySelector('#user-select-all').checked = false;
        updateBulkSelectionUI();
    }
    if (tbody) {
        replaceRows('<tr><td colspan="11">Cargando…</td></tr>', []);
    } else {
        container.innerHTML = loadingHtml();
    }
    try {
        var myRole = state.user.role;
        var title = myRole === 'admin' ? 'Gestion de Usuarios' : 'Mi Equipo';
        var desc = myRole === 'admin' ? 'Administradores de equipo y miembros' : 'Crear y gestionar miembros de tu equipo';

        // Build filter params
        var params = new URLSearchParams();
        var searchVal = search ? search.value.trim() : '';
        var roleFilterVal = filter ? filter.value : '';
        if (searchVal) params.set('search', searchVal);
        if (roleFilterVal) params.set('role', roleFilterVal);
        var qs = params.toString();

        var data = await api('/api/users' + (qs ? '?' + qs : ''));
        if (!isCurrent()) return;
        container.dataset.usersQuery = qs;
        const actions = viewer.userActions = data.actions || {};
        function applyActions() {
            const btn = container.querySelector('#refill-phones');
            if (window.StaffUI) {
                if (!container.querySelector('[data-staff]')) btn.insertAdjacentHTML('beforebegin', StaffUI.button());
                container.querySelector('[data-staff]').hidden = actions.manage === false;
            }
            btn.style.display = actions.manage === false || actions.voice === false ? 'none' : '';
            btn.textContent = smsText('Asignar extensiones pendientes','一键补分配分机');
            btn.onclick = () => refillPhones(container);
            const visibility = {
                showBulkCreateModal: actions.create,
                showBulkPasswordModal: actions.manage !== false && actions.export !== false, bulkDeleteUsers: actions.manage,
                exportUsers: actions.export,
                showAddUserModal: actions.create !== false || actions.create_data !== false
            };
            for (const [fn, enabled] of Object.entries(visibility)) {
                const button = container.querySelector('button[onclick="' + fn + '()"]');
                if (button) button.style.display = enabled === false ? 'none' : '';
            }
        }
        var rows = data.users.map(function(u) {
            var canEdit = false;
            if (myRole === 'admin') canEdit = u.id !== state.user.id;
            else if (myRole === 'team_admin') canEdit = ['team_member','data_agent'].includes(u.role) && u.team_creator_id === state.user.id;
            const canViewPolicy = myRole === 'admin' || canEdit;
            canEdit = canEdit && actions.manage !== false;
            var checkbox = canEdit ? '<input type="checkbox" class="user-row-check" data-id="' + u.id + '" data-username="' + escapeHtml(u.username) + '" onchange="onBulkUserSelect()" style="width:16px;height:16px;accent-color:var(--primary);cursor:pointer;">' : '';
            var editBtn = canEdit ? '<button class="btn btn-ghost btn-sm btn-icon" onclick="showEditUserModal(' + u.id + ')" title="Editar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg></button>' : '';
            var roleBtn = u.role !== 'admin' && canViewPolicy
                ? '<button class="btn btn-secondary btn-sm" onclick="showPermModal(' + u.id + ')">Permisos</button>' : '';
            var deleteBtn = canEdit ? '<button class="btn btn-ghost btn-sm btn-icon" onclick="deleteUser(' + u.id + ')" title="Archivar" style="color:var(--danger);"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg></button>' : '';
            var teamCell = u.team_affiliation ? '<span class="text-sm">' + escapeHtml(u.team_affiliation) + '</span>' : '<span class="text-sm text-secondary">-</span>';
            var extCell = u.extnumber ? '<span class="badge badge-blue" title="Extension de voz Infinity">' + escapeHtml(u.extnumber) + '</span>' : '<span class="text-sm text-secondary">-</span>';
            var countryLabels = {mx: 'Mexico', co: 'Colombia', pe: 'Peru', ar: 'Argentina'};
            var countryCell = u.country ? '<span data-ui class="text-sm">' + escapeHtml(countryLabels[u.country] || u.country) + '</span>' : '<span class="text-sm text-secondary">-</span>';
            var categoryCell = '<span class="text-sm text-secondary">-</span>';
            if (myRole === 'admin' || myRole === 'team_admin') {
                if (u.category_name) {
                    categoryCell = '<span class="badge badge-gray">' + escapeHtml(u.category_name) + ' · ' + retentionLabel(u.category_retention_days) + '</span>';
                } else {
                    categoryCell = '<span class="text-sm text-secondary" data-ui>Por defecto</span>';
                }
            }
            return '<tr><td style="width:40px;">' + checkbox + '</td><td><strong>' + escapeHtml(u.username) + '</strong></td><td>' + escapeHtml(u.full_name || '-') + '</td><td><span class="badge ' + (ROLE_BADGE[u.role]||'badge-gray') + '">' + escapeHtml(u.group_lead ? smsText('Líder de grupo','组长') : u.role_label || ROLE_LABELS[u.role] || u.role) + '</span></td><td>' + teamCell + '</td><td>' + extCell + '</td><td>' + countryCell + '</td>' + ((myRole === 'admin' || myRole === 'team_admin') ? '<td>' + categoryCell + '</td>' : '') + '<td><span class="badge ' + (u.is_active ? 'badge-green' : 'badge-red') + '">' + (u.is_active ? 'Activo' : 'Desactivado') + '</span></td><td class="text-sm text-secondary">' + formatDate(u.created_at) + '</td><td style="white-space:nowrap;">' + editBtn + roleBtn + deleteBtn + '</td></tr>';
        }).join('');

        if (tbody) {
            replaceRows(rows || '<tr><td colspan="11" class="empty-state">Sin usuarios</td></tr>', data.users);
            applyActions();
            return;
        }

        // The full role catalogue is restricted to system administrators.
        var customRoles = myRole === 'admin' ? await loadCustomRoles() : [];
        if (!isCurrent()) return;
        var roleOptions = '<option value="">Todos los roles</option>';
        if (myRole === 'admin') {
            roleOptions += '<option value="admin">Administrador del Sistema</option><option value="team_admin">Administrador de Equipo</option><option value="team_member">Miembro de Equipo</option>';
            roleOptions += customRolesOptionHTML(customRoles);
        } else {
            roleOptions += '<option value="team_member">Miembro de Equipo</option><option value="data_agent">Data Agent</option>';
        }

        roleOptions += '<option value="group-lead">' + smsText('Líder de grupo','组长') + '</option>';
        var userCols = (myRole === 'admin' || myRole === 'team_admin') ? 11 : 10;
        container.innerHTML = '<div class="flex-between mb-4"><div><h1 style="font-size:22px;font-weight:700;">' + title + '</h1><p class="text-secondary" style="margin-top:4px;">' + desc + '</p></div><div style="display:flex;gap:8px;flex-wrap:wrap;">' + '<button class="btn btn-secondary btn-sm" onclick="showBulkCreateModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="12" y1="18" x2="12" y2="12"></line><line x1="9" y1="15" x2="15" y2="15"></line></svg> Creacion Masiva</button><button class="btn btn-secondary btn-sm" onclick="showBulkPasswordModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"></path></svg> Clave Masiva</button><button class="btn btn-secondary btn-sm" onclick="exportUsers()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg> Exportar</button><button class="btn btn-secondary btn-sm" id="refill-phones"></button><button class="btn btn-danger btn-sm" id="bulk-delete-btn" onclick="bulkDeleteUsers()" disabled style="opacity:0.5;cursor:not-allowed;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg> Archivar (<span id="bulk-selected-count">0</span>)</button><button class="btn btn-primary btn-sm" onclick="showAddUserModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nuevo</button></div></div><div id="bulk-action-bar" class="card mb-3" style="display:none;padding:10px 16px;background:var(--light-blue);border-color:var(--primary);"></div><div class="card mb-3"><div style="display:flex;gap:12px;align-items:center;padding:12px 16px;flex-wrap:wrap;"><div style="flex:1;min-width:200px;position:relative;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="position:absolute;left:12px;top:50%;transform:translateY(-50%);color:var(--text-secondary);"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg><input type="text" id="user-search" class="form-control" placeholder="Buscar por usuario o nombre..." value="' + escapeHtml(searchVal) + '" style="padding-left:36px;" oninput="debounceRenderUsers()"></div><select id="user-role-filter" class="form-control" style="width:auto;min-width:180px;" onchange="renderUsers(document.getElementById(\'page-content\'))">' + roleOptions + '</select></div></div><div class="card"><div class="table-container"><table><thead><tr><th style="width:40px;"><input type="checkbox" id="user-select-all" onchange="toggleAllUsers(this)" style="width:16px;height:16px;accent-color:var(--primary);cursor:pointer;"></th><th>Usuario</th><th>Nombre Completo</th><th>Rol</th><th>Equipo</th><th>Extension</th><th>Pais</th>' + (userCols === 11 ? '<th>Categoria</th>' : '') + '<th>Estado</th><th>Creado</th><th>Acciones</th></tr></thead><tbody>' + (rows || '<tr><td colspan="' + userCols + '" class="empty-state">Sin usuarios</td></tr>') + '</tbody></table></div></div>';
        applyActions();
        window._users = data.users;
        if (myRole === 'admin') {
            const ops = document.createElement('button');
            ops.className = 'btn btn-secondary btn-sm';
            ops.textContent = 'Control operativo';
            ops.onclick = () => { clearTimeout(_userSearchTimer); ++_userListRequest; renderOperations(container); };
            container.querySelector('h1').after(ops);
        }
        if (myRole === 'team_admin') {
            container.querySelector('h1').insertAdjacentHTML('afterend',
                '<button class="btn btn-secondary btn-sm" onclick="showPermModal(' + state.user.id + ')">Mis países autorizados</button>');
        }
    } catch (err) {
        if (!isCurrent()) return;
        if (tbody) {
            replaceRows('<tr><td colspan="11" class="empty-state">' + escapeHtml(err.message) + '</td></tr>', []);
        } else {
            container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
        }
    }
}

var _userListRequest = 0;
var _userSearchTimer = null;
function debounceRenderUsers() {
    delete document.getElementById('page-content').dataset.usersQuery;
    clearTimeout(_userSearchTimer);
    ++_userListRequest;
    _userSearchTimer = setTimeout(function() { renderUsers(document.getElementById('page-content')); }, 300);
}

let poolRequest = 0;
async function refreshAgentPools() {
    const request = ++poolRequest;
    const viewer = state.user;
    try {
        const data = await api('/api/users/extension-availability');
        if (request !== poolRequest || viewer !== state.user || state.currentPage !== 'users') return false;
        viewer.agentCountries = data.agent_countries;
        return true;
    } catch (err) {
        showToast(err.message,'error');
        return false;
    }
}

async function showAddUserModal() {
    if (!await refreshAgentPools()) return;
    var myRole = state.user.role;
    var roleOptions = '';
    if (myRole === 'admin') {
        var customRoles = await loadCustomRoles();
        roleOptions = '<option value="team_admin">Administrador de Equipo</option><option value="team_member">Miembro de Equipo</option>';
        roleOptions += customRolesOptionHTML(customRoles);
    } else if (myRole === 'team_admin') {
        const actions = state.user.userActions || {};
        if (actions.create !== false) roleOptions += '<option value="team_member">Miembro de Equipo</option>';
        if (actions.create_data !== false) roleOptions += '<option value="data_agent">Data Agent</option>';
        if (!roleOptions) return showToast('Creación no autorizada', 'error');
    }
    const grants = state.user.userActions || {};
    if (myRole === 'admin' || (myRole === 'team_admin' && grants.create_data && grants.manage && grants.data)) {
        roleOptions += '<option value="group_lead" data-lead="1">' + smsText('Líder de grupo','组长') + '</option>';
    }
    const infoText = smsText('Los líderes y Data Agents empiezan sin miembros. Asigne miembros en Permisos → Datos. Solo los líderes pueden restablecer sus contraseñas.',
        '组长和 Data Agent 创建后名单为空。请在“权限 → 数据”中分配员工。组长可重置已分配员工的密码。');
    const countryFieldHtml = '<div class="form-group" id="add-country-group"><label for="add-user-country" id="add-country-label"></label><select name="country" id="add-user-country" onchange="updateAgentExtension()"></select><small class="text-secondary" id="add-country-hint"></small></div>';

    var extFieldHtml = '<div class="form-group"><label style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" name="assign_extension" style="width:16px;height:16px;accent-color:var(--primary);"><span>Asignar una extension/telefono automaticamente</span></label><small class="text-secondary">' + smsText('El sistema elige una extension libre del pool del pais seleccionado. No se permite escribir el numero manualmente; si no hay extensiones libres, pida al administrador del sistema que agregue mas.','系统自动选择对应国家的空闲分机，不支持手动输入。分机不足时请联系系统管理员补充。') + '</small></div>';
    var categoryHtml = await categoryFieldHtml(null);
    // Equipo assignment only for system admin creating member/custom-role accounts.
    var equipoHtml = '';
    if (myRole === 'admin') {
        equipoHtml = await equipoSelectHtml('');
    }
    showModal('Nuevo Usuario', '<form onsubmit="handleAddUser(event)"><div class="form-group"><label>Nombre de usuario *</label><input type="text" name="username" required></div><div class="form-group"><label>Nombre completo</label><input type="text" name="full_name"></div><div class="form-group"><label>Contrasena *</label><input type="password" name="password" required minlength="6"><small class="text-secondary">Minimo 6 caracteres</small></div><div class="form-group"><label>Rol</label><select name="role" id="add-user-role" onchange="toggleApiConfig()">' + roleOptions + '</select><small class="text-secondary">' + infoText + '</small></div>' + equipoHtml + countryFieldHtml + categoryHtml + extFieldHtml + '<div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Crear</button></div></form>');
    toggleApiConfig();
    const team = document.getElementById('user-equipo-select');
    if (team) team.onchange = toggleApiConfig;

}

async function categoryFieldHtml(selectedId, batch = false) {
    if (state.user.role !== 'admin' && state.user.role !== 'team_admin') return '';
    let cats;
    const label = smsText('Categoría de empleado', '员工类别');
    try {
        cats = (await api('/api/user-categories')).categories;
        if (!Array.isArray(cats)) throw new Error('Invalid categories');
    } catch {
        return '<div class="form-group" role="alert"><label>' + label + '</label>' +
            smsText('Error al cargar. Vuelva a abrir el formulario para reintentar. Se mantiene la categoría actual o predeterminada.',
                    '类别加载失败，请重新打开窗口重试。继续操作将保留原类别或使用默认类别。') + '</div>';
    }
    var options = cats.map(function(c) {
        var sel = (parseInt(selectedId, 10) === c.id) ? ' selected' : '';
        var label = c.name + ' (' + smsText(retentionLabel(c.retention_days), c.retention_days + ' 天') + ')';
        return '<option value="' + c.id + '"' + sel + '>' + escapeHtml(label) + '</option>';
    }).join('');
    const help = batch
        ? smsText('Se aplica a toda la lista o al archivo Excel y define la retención de contactos.', '适用于本批粘贴或 Excel 上传的全部账户，决定联系人保留天数。')
        : smsText('Define los días de retención de contactos.', '决定联系人保留天数。');
    return '<div class="form-group"><label for="user-category">' + label +
        '</label><select id="user-category" name="category_id"><option value="">' +
        smsText('Por defecto','默认') + '</option>' + options + '</select><small class="text-secondary">' + help + '</small></div>';

}

var COUNTRY_LABELS_UI = {mx: 'Mexico', co: 'Colombia', pe: 'Peru', ar: 'Argentina'};
function countryName(cc) { return COUNTRY_LABELS_UI[cc] || (cc ? cc.toUpperCase() : ''); }
function agentCountries() {
    const id = state.user.role === 'admin' ? document.getElementById('user-equipo-select')?.value : state.user.id;
    return state.user.agentCountries?.[id];
}

function agentOptions(admin) {
    const labels = {mx:smsText('México','墨西哥'),pe:smsText('Perú','秘鲁'),
        co:smsText('Colombia','哥伦比亚'),ar:smsText('Argentina','阿根廷')};
    const team = agentCountries();
    const codes = admin ? Object.keys(labels) : Object.keys(team?.routes || {});
    const first = admin ? smsText('Seleccione país','请选择国家') :
        smsText('Sin asignar canales','暂不分配通道');
    return '<option value="">'+first+'</option>'+codes.filter(cc=>labels[cc]).map(cc=>
        '<option value="'+cc+'">'+labels[cc]+'</option>').join('');
}

// Preserve an explicit opt-out for this dialog, even across country changes.
function showExtensionCapacity(ext, team, countries) {
    if (!ext.capacityNote) {
        const note = document.createElement('div');
        note.className = 'mt-2';
        note.setAttribute('role','status');
        ext.closest('.form-group').append(note);
        ext.capacityNote = note;
        ext.addEventListener('change', () => {
            ext.optOut = !ext.checked;
            ext.renderCapacity();
        });
    }
    const demand = new Map();
    for (const code of countries) {
        const cc = code;
        if (team?.routes[cc]?.voice === true)
            demand.set(cc,(demand.get(cc) || 0)+1);
    }
    ext.disabled = !demand.size;
    ext.checked = !ext.disabled && !ext.optOut;
    ext.renderCapacity = () => {
        const lines = [];
        let shortage = false;
        for (const [cc,count] of demand) {
            const free = team.free?.[cc] ?? 0;
            const needed = ext.checked ? count : 0;
            shortage ||= needed > free;
            lines.push(cc.toUpperCase() + smsText(' · Disponibles ', ' · 可用 ') + free +
                smsText(' · Necesarias ', ' · 需要 ') + needed +
                smsText(' · Restantes ', ' · 分配后剩余 ') + Math.max(0,free-needed));
        }
        if (!demand.size) lines.push(smsText('Sin permiso de telefonía para esta selección.','当前选择无话机分配权限。'));
        if (shortage) lines.push(smsText('Faltan extensiones. Ajuste la lista o desmarque la asignación.',
            '分机不足，请调整名单或取消自动分配。'));
        ext.capacityNote.textContent = lines.join('  /  ');
        ext.capacityNote.style.color = shortage ? 'var(--danger)' : 'var(--text-secondary)';
        ext.setCustomValidity(shortage ? lines.at(-1) : '');
    };
    ext.renderCapacity();
}

function updateAgentExtension() {
    const role = document.getElementById('add-user-role');
    const select = document.getElementById('add-user-country');
    const ext = role.form.elements.assign_extension;
    const team = agentCountries();
    const flags = team?.routes[select.value];
    if (role.value === 'team_member' && team) {
        showExtensionCapacity(ext,team,[select.value]);
    } else {
        ext.disabled = role.selectedOptions[0]?.dataset.lead === '1' || role.value === 'data_agent' || role.value === 'team_member';
        ext.checked = false;
        ext.setCustomValidity('');
        if (ext.capacityNote) {
            ext.capacityNote.textContent = '';
            ext.renderCapacity = () => {};
        }
    }
    if (role.value === 'team_member') {
        document.getElementById('add-country-hint').textContent = !team ?
            smsText('Seleccione un equipo para elegir país.','请先选择团队，再选择国家。') :
            smsText('Se aplican los permisos y límites del equipo.','按团队授权和国家额度执行。') +
            (select.value && flags ?
                (flags.sms ? ' SMS' : '') + (flags.voice ? smsText(' · Telefonía',' · 电话') : '') : '');
    }
}

function toggleApiConfig() {
    const role = document.getElementById('add-user-role').value;
    const admin = role === 'team_admin', member = role === 'team_member';
    const group = document.getElementById('equipo-field-group');
    const teamSelect = document.getElementById('user-equipo-select');
    if (teamSelect) teamSelect.required = role === 'data_agent' || document.getElementById('add-user-role').selectedOptions[0]?.dataset.lead === '1';
    if (group) group.style.display = admin ? 'none' : '';
    const select = document.getElementById('add-user-country');
    document.getElementById('add-country-group').style.display = admin || member ? '' : 'none';
    document.getElementById('add-country-label').textContent = admin ?
        smsText('País del administrador *','管理员国家 *') : smsText('País del agente','员工国家');
    select.innerHTML = agentOptions(admin);
    select.required = admin;
    select.disabled = !admin && (!member || !agentCountries());
    document.getElementById('add-country-hint').textContent = '';
    updateAgentExtension();
}

async function handleAddUser(event) {
    event.preventDefault(); var form = event.target;
    var body = { username: form.username.value.trim(), full_name: form.full_name.value.trim(), password: form.password.value, role: form.role.value, country: form.country ? form.country.value : '', assign_extension: !!form.assign_extension.checked };
    if (form.role.selectedOptions[0]?.dataset.lead === '1') {
        body.role = 'data_agent';
        body.group_lead = true;
    }
    if (form.category_id) { body.category_id = form.category_id.value ? parseInt(form.category_id.value) : null; }
    var apiConfigSelect = form.querySelector('select[name="api_config_id"]');
    if (apiConfigSelect && apiConfigSelect.value) {
        body.api_config_id = parseInt(apiConfigSelect.value);
    }
    var equipoSelect = form.querySelector('select[name="team_creator_id"]');
    if (equipoSelect) { body.team_creator_id = equipoSelect.value ? parseInt(equipoSelect.value) : null; }
    try { await api('/api/users', { method: 'POST', body: body }); hideModal(); showToast('Usuario creado', 'success'); renderUsers(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

async function showEditUserModal(id) {
    var u = (window._users || []).find(function(usr) { return usr.id === id; });
    if (!u) return;
    var extHtml;
    if (u.assigned_voice_country || (u.role === 'team_member' && !u.extnumber)) {
        extHtml = '<div class="form-group"><label>Telefonía · ' + escapeHtml((u.assigned_voice_country || u.country || '').toUpperCase()) +
            '</label><span class="badge badge-blue">' + escapeHtml(u.extnumber || '') +
            '</span> <small>Para cambiar o liberar esta extensión, abre Permisos → Servicios.</small></div>';
    } else if (u.extnumber) {
        extHtml = '<div class="form-group"><label>Extension / Telefono asignado</label><div style="display:flex;align-items:center;gap:10px;"><span class="badge badge-blue" style="font-size:14px;padding:6px 12px;">' + escapeHtml(u.extnumber) + '</span><button type="button" class="btn btn-secondary btn-sm" onclick="releaseUserExtension(' + id + ')">Liberar extension</button></div><small class="text-secondary">El numero lo asigna el sistema y no se puede editar manualmente.</small></div>';
    } else {
        extHtml = '<div class="form-group"><label style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" name="assign_extension" style="width:16px;height:16px;accent-color:var(--primary);"><span>Asignar una extension/telefono automaticamente</span></label><small class="text-secondary">El sistema elige una extension libre del pool del pais. Si no hay disponibles, pida al administrador del sistema que agregue mas.</small></div>';
    }
    if (u.role === 'data_agent' || state.user.userActions?.voice === false ||
        (!u.extnumber && state.user.userActions?.auto_voice === false)) extHtml = '';
    var currentCountry = u.country || '';
    var countryOpts = function(selected) {
        return '<option value="mx"' + (selected==='mx'?' selected':'') + '>Mexico</option>' +
               '<option value="co"' + (selected==='co'?' selected':'') + '>Colombia</option>' +
               '<option value="pe"' + (selected==='pe'?' selected':'') + '>Peru</option>' +
               '<option value="ar"' + (selected==='ar'?' selected':'') + '>Argentina</option>';
    };
    var countryHtml;
    if (u.role === 'team_admin') {
        var placeholder = currentCountry ? '' : '<option value="" selected disabled>Seleccionar pais...</option>';
        countryHtml = '<div class="form-group"><label>Pais del administrador *</label><select name="country" required>' + placeholder + countryOpts(currentCountry) + '</select><small class="text-secondary">'+smsText('País de la cuenta. No cambia las rutas del personal.','管理员账户国家，不影响员工线路。')+'</small></div>';
    } else {
        var inheritLabel = currentCountry ? countryName(currentCountry) : smsText('Sin asignar','未指定');
        countryHtml = '<div class="form-group"><label>'+smsText('País','国家')+'</label><input type="hidden" name="country" id="edit-user-country-hidden" value="'+escapeHtml(u.country || '')+'"><strong id="edit-user-country-inherit">'+escapeHtml(inheritLabel)+'</strong></div>';
    }
    var categoryHtml = await categoryFieldHtml(u.category_id);
    // Equipo assignment for system admin (member/custom-role accounts only).
    var editEquipoHtml = '';
    if (state.user.role === 'admin' && u.role !== 'team_admin' && u.role !== 'admin') {
        editEquipoHtml = await equipoSelectHtml(u.team_creator_id);
    }
    showModal('Editar Usuario', '<form onsubmit="handleEditUser(event, ' + id + ')"><div class="form-group"><label>Nombre de usuario</label><input type="text" value="' + escapeHtml(u.username) + '" disabled style="background:var(--bg);"></div><div class="form-group"><label>Rol</label><input type="text" value="' + escapeHtml(ROLE_LABELS[u.role]||u.role) + '" disabled style="background:var(--bg);"><small class="text-secondary">El rol no se puede cambiar despues de la creacion</small></div>' + editEquipoHtml + '<div class="form-group"><label>Nombre completo</label><input type="text" name="full_name" value="' + escapeHtml(u.full_name || '') + '"></div>' + countryHtml + categoryHtml + extHtml + '<div class="form-group"><label>Nueva contrasena (dejar vacio para no cambiar)</label><input type="password" name="password" minlength="6"></div><div class="form-group"><label>Estado</label><select name="is_active"><option value="1"' + (u.is_active?' selected':'') + '>Activo</option><option value="0"' + (!u.is_active?' selected':'') + '>Desactivado</option></select></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Actualizar</button></div></form>');
}

async function handleEditUser(event, id) {
    event.preventDefault(); var form = event.target;
    try {
        var body = { full_name: form.full_name.value.trim(), country: form.country.value, is_active: parseInt(form.is_active.value) };
        if (form.password.value) body.password = form.password.value;
        if (form.assign_extension) body.assign_extension = !!form.assign_extension.checked;
        if (form.category_id) { body.category_id = form.category_id.value ? parseInt(form.category_id.value) : null; }
        var equipoSelect = form.querySelector('select[name="team_creator_id"]');
        if (equipoSelect) { body.team_creator_id = equipoSelect.value ? parseInt(equipoSelect.value) : null; }
        await api('/api/users/' + id, { method: 'PUT', body: body });
        hideModal(); showToast('Usuario actualizado', 'success'); renderUsers(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
}

async function releaseUserExtension(id) {
    const account = (window._users || []).find(u => u.id === id);
    if (!account?.extnumber) return;
    if (!panelConfirm('Seguro que deseas liberar la extension/telefono de este usuario? Volvera al pool y quedara disponible para otro agente.')) return;
    try {
        await api('/api/users/' + id, { method: 'PUT', body: { release_extension: true, expected_extension: account.extnumber } });
        hideModal(); showToast('Extension liberada', 'success'); renderUsers(document.getElementById('page-content'));
    } catch (err) { showToast(err.message, 'error'); }
}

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

async function deleteUser(id) {
    if (!panelConfirm('¿Archivar este usuario? Se bloqueará el acceso y se conservarán el historial y el equipo.')) return;
    try { await api('/api/users/' + id, { method: 'DELETE' }); showToast('Usuario archivado', 'success'); renderUsers(document.getElementById('page-content')); }
    catch (err) { showToast(err.message, 'error'); }
}

// ============================================================
// Bulk user operations
// ============================================================
function getSelectedUsers() {
    var checks = document.querySelectorAll('.user-row-check:checked');
    return Array.prototype.map.call(checks, function(cb) {
        return { id: parseInt(cb.getAttribute('data-id')), username: cb.getAttribute('data-username') };
    });
}

function onBulkUserSelect() {
    updateBulkSelectionUI();
}

function toggleAllUsers(master) {
    document.querySelectorAll('.user-row-check').forEach(function(cb) { cb.checked = master.checked; });
    updateBulkSelectionUI();
}

function updateBulkSelectionUI() {
    var selected = getSelectedUsers();
    var countEl = document.getElementById('bulk-selected-count');
    var btn = document.getElementById('bulk-delete-btn');
    if (countEl) countEl.textContent = selected.length;
    if (btn) {
        if (selected.length > 0) {
            btn.disabled = false;
            btn.style.opacity = '1';
            btn.style.cursor = 'pointer';
        } else {
            btn.disabled = true;
            btn.style.opacity = '0.5';
            btn.style.cursor = 'not-allowed';
        }
    }
    // Sync master checkbox state
    var all = document.querySelectorAll('.user-row-check');
    var master = document.getElementById('user-select-all');
    if (master && all.length) {
        master.checked = selected.length === all.length;
    }
}

async function bulkDeleteUsers() {
    var selected = getSelectedUsers();
    if (!selected.length) { showToast('Selecciona al menos un usuario', 'error'); return; }
    if (!panelConfirm('¿Archivar ' + selected.length + ' usuario(s)? Se bloqueará el acceso y se conservarán el historial y el equipo.')) return;
    var ids = selected.map(function(u) { return u.id; });
    try {
        var result = await api('/api/users/bulk-delete', { method: 'POST', body: { ids: ids } });
        var msg = 'Archivados: ' + result.deleted_count;
        if (result.error_count > 0) msg += '. Errores: ' + result.error_count;
        showToast(msg, result.error_count > 0 ? 'error' : 'success');
        renderUsers(document.getElementById('page-content'));
    } catch (err) {
        showToast(err.message, 'error');
    }
}

async function showBulkCreateModal() {
    if (state.user.role === 'team_admin' && !await refreshAgentPools()) return;
    var myRole = state.user.role;
    if (myRole !== 'admin' && myRole !== 'team_admin') { showToast('Permisos insuficientes', 'error'); return; }



    const categoryHtml = await categoryFieldHtml(null, true);
    var defaultPwdMsg = myRole === 'admin'
        ? 'Se crearan Administradores de Equipo.'
        : 'Se crearan Miembros de Equipo bajo tu gestion.';

    showModal('Creacion Masiva de Usuarios',
        '<form data-batch onsubmit="handleBulkCreate(event)">' + batchHint() +
            '<div style="margin-bottom:12px;">' +
                '<a href="/api/users/template?v=ar1" download="plantilla_usuarios.xlsx" class="btn btn-secondary" style="font-size:13px;padding:6px 12px;">⬇ Descargar plantilla Excel</a>' +
                '<label for="bulk-import-file" style="display:block;margin-top:12px">'+smsText('Subir Excel (.xlsx) o pegar usuarios abajo','上传 Excel（.xlsx）或在下方粘贴账户')+'</label>' +
                '<input type="file" id="bulk-import-file" accept=".xlsx" style="max-width:100%">' +
                '<button type="button" class="btn btn-secondary btn-sm" id="bulk-remove-file" style="display:none">'+smsText('Quitar archivo y volver a la lista','移除文件并返回手动输入')+'</button>' +
            '</div>' +
            '<div class="form-group"><label>' + (myRole === 'admin' ? 'Pais por defecto * (obligatorio para administradores)' : 'Pais por defecto (para asignar extensiones)') + '</label>' +
                '<select id="bulk-country" style="max-width:280px;">' + agentOptions(myRole === 'admin') + '</select>' +
                '<small class="text-secondary">'+smsText('El país de la fila tiene prioridad.','每行填写的国家优先。')+'</small>' +
            '</div>' +
            categoryHtml +
            '<div class="form-group"><label>Lista de usuarios *</label>' +
                '<textarea name="users_text" id="bulk-users-text" rows="10" style="width:100%;font-family:monospace;font-size:13px;" placeholder="usuario,contrasena,nombre_completo,pais&#10;jperez,,Juan Perez,mx&#10;mlopez,,Maria Lopez,pe&#10;garcia,,,AR" required></textarea>' +
                '<small class="text-secondary">Formato: <strong>usuario,contrasena,nombre_completo,pais</strong> (una linea por usuario). Solo el <strong>usuario es obligatorio</strong>; contrasena, nombre y pais son opcionales. Use un país de la lista. Las <strong>extensiones no se indican aqui</strong>: se asignan automaticamente marcando la opcion inferior. ' +
                '<br>Descargue la plantilla Excel o pegue datos desde Excel/CSV (use coma como separador).</small>' +
            '</div>' +
            '<div class="form-group"><label>Contrasena por defecto (opcional)</label>' +
                '<input type="password" autocomplete="new-password" name="default_password" id="bulk-default-pwd" placeholder="Se usa cuando la linea no trae contrasena" minlength="6">' +
                '<small class="text-secondary">Si falta la contraseña de una cuenta, se asignara esta contrasena.</small>' +
            '</div>' +
            '<div class="form-group"><label style="display:flex;align-items:center;gap:8px;cursor:pointer;"><input type="checkbox" id="bulk-assign-ext" style="width:16px;height:16px;accent-color:var(--primary);"><span>'+smsText('Asignar extensión automáticamente a las cuentas autorizadas','为有话机权限的账户自动分配分机')+'</span></label><small class="text-secondary">'+smsText('Solo se usan extensiones del país de cada fila.','仅从每行对应国家的分机池分配。')+'</small></div>' +
            '<div style="background:var(--light-blue);padding:10px 12px;border-radius:8px;font-size:13px;color:var(--text-secondary);margin-bottom:12px;">' + defaultPwdMsg + ' Maximo 500 usuarios por carga.</div>' +
            '<div id="bulk-result" style="display:none;margin-bottom:12px;"></div>' +
            '<div class="modal-footer" style="padding:16px 0 0;">' +
                '<button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button>' +
                '<button type="submit" class="btn btn-primary" id="bulk-create-submit">Crear Usuarios</button>' +
            '</div>' +
        '</form>'
    );
    const file = document.getElementById('bulk-import-file');
    const text = document.getElementById('bulk-users-text');
    const remove = document.getElementById('bulk-remove-file');
    const submit = document.getElementById('bulk-create-submit');
    const createLabel = submit.textContent;
    file.addEventListener('change', () => {
        const excel = file.files.length > 0;
        text.disabled = excel;
        text.closest('.form-group').hidden = excel;
        remove.style.display = excel ? 'inline-flex' : 'none';
        submit.textContent = excel ? smsText('Importar Excel','导入 Excel') : createLabel;
        document.getElementById('bulk-result').style.display = 'none';
    });
    remove.addEventListener('click', () => {
        if (submit.disabled || file.disabled) return;
        file.value = '';
        file.dispatchEvent(new Event('change'));
    });
    file.form.addEventListener('reset', () => { remove.style.display = 'none'; });
    bindBatchCountry();
}

function bindBatchCountry() {
    if (state.user.role !== 'team_admin') return;
    const select = document.getElementById('bulk-country');
    const ext = document.getElementById('bulk-assign-ext');
    const text = document.getElementById('bulk-users-text');
    const file = document.getElementById('bulk-import-file');
    let rows = [], generation = 0, error = '';
    const refresh = () => {
        const countries = text && !text.disabled ? parseBulkUsersText(text.value,'',select.value).users.map(u=>u.country)
            : rows.map(cc=>cc || select.value);
        showExtensionCapacity(ext,agentCountries(),countries.length ? countries : [select.value]);
        if (error) {
            ext.capacityNote.textContent = error;
            file.setCustomValidity(error);
        }
    };
    select.onchange = refresh;
    if (text) text.addEventListener('input',refresh);
    if (file) file.addEventListener('change',async () => {
        const current = ++generation;
        rows = [];
        file.setCustomValidity('');
        error = '';
        if (!file.files.length) return refresh();
        error = smsText('Revisando países del Excel…','正在检查 Excel 国家…');
        refresh();
        const body = new FormData();
        body.append('file',file.files[0]);
        try {
            const data = await api('/api/users/extension-preview',{method:'POST',body});
            if (current !== generation || !file.isConnected) return;
            rows = data.countries;
            file.setCustomValidity('');
            error = '';
        } catch (e) {
            if (current !== generation || !file.isConnected) return;
            error = e.message;
        }
        refresh();
    });
    refresh();
}

function normalizeCountryInput(val) {
    if (!val) return '';
    var v = String(val).trim().toLowerCase();
    if (!v) return '';
    if (['mx', 'mexico', 'méxico', 'mex', '52', '+52', '墨西哥'].indexOf(v) >= 0) return 'mx';
    if (['co', 'colombia', 'col', '57', '+57', '哥伦比亚'].indexOf(v) >= 0) return 'co';
    if (['pe', 'peru', 'perú', 'per', '51', '+51', '秘鲁'].indexOf(v) >= 0) return 'pe';
    if (['ar', 'argentina', '54', '+54', '阿根廷'].indexOf(v) >= 0) return 'ar';
    return '';
}

function parseBulkUsersText(text, defaultPassword, defaultCountry) {
    var users = [];
    var errors = [];
    var lines = text.split(/\r?\n/);
    var country = normalizeCountryInput(defaultCountry);
    lines.forEach(function(line, idx) {
        // A leading tab is an empty username cell. Trim only after splitting.
        if (!line.trim()) return;
        const delimiter = line.includes('\t') ? '\t' : line.includes(';') ? ';' : ',';
        const parts = line.split(delimiter).map(p => p.trim());
        if (parts.length > 4 || /[,;]/.test(parts[0]) || (delimiter === ';' && line.includes(','))) {
            errors.push({ line: idx + 1, error: smsText('Revise las columnas y el separador.', '请检查列数和分隔符。') });
            return;
        }
        var username = parts[0] || '';
        var password = parts[1] || defaultPassword || '';
        // The 3rd field is the full name; the 4th (optional) is the country.
        // Extensions are never read from text (auto-allocated by the system).
        var full_name = parts[2] || '';
        var lineCountry = parts[3] ? (normalizeCountryInput(parts[3]) || parts[3]) : country;
        if (!username) {
            errors.push({ line: idx + 1, error: smsText('Usuario vacío', '用户名不能为空') });
            return;
        }
        if (password && password.length < 6) {
            errors.push({ line: idx + 1, username: username, error: 'Contrasena minima de 6 caracteres' });
            return;
        }
        users.push({ username: username, password: password, full_name: full_name, country: lineCountry });
    });
    return { users: users, errors: errors };
}

async function handleBulkCreate(event) {
    event.preventDefault();
    var form = event.target;
    if (document.getElementById('bulk-import-file').files.length) return handleBulkImport(event);
    var text = document.getElementById('bulk-users-text').value;
    var defaultPassword = document.getElementById('bulk-default-pwd').value.trim();
    var defaultCountry = document.getElementById('bulk-country') ? document.getElementById('bulk-country').value : '';
    var apiConfigSelect = document.getElementById('bulk-api-config');
    var apiConfigId = apiConfigSelect ? parseInt(apiConfigSelect.value) : null;
    var assignExtensions = document.getElementById('bulk-assign-ext') ? document.getElementById('bulk-assign-ext').checked : false;

    // Al crear Administradores de Equipo el pais es obligatorio (default o por linea).
    if (state.user.role === 'admin' && !defaultCountry) {
        showToast('Selecciona un pais por defecto para los Administradores de Equipo (o indiquelo por linea)', 'error');
        return;
    }

    var parsed = parseBulkUsersText(text, defaultPassword, defaultCountry);

    var resultEl = document.getElementById('bulk-result');
    function showResult(html, type) {
        resultEl.style.display = 'block';
        resultEl.style.padding = '10px 12px';
        resultEl.style.borderRadius = '8px';
        resultEl.style.fontSize = '13px';
        resultEl.style.background = type === 'error' ? '#FEE2E2' : '#ECFDF5';
        resultEl.style.color = type === 'error' ? 'var(--danger)' : 'var(--success)';
        resultEl.innerHTML = html;
    }

    if (parsed.errors.length) {
        var errHtml = '<strong>Errores en el formato:</strong><ul style="margin:6px 0 0;padding-left:18px;">' +
            parsed.errors.map(function(e) { return '<li>Linea ' + e.line + (e.username ? ' (' + escapeHtml(e.username) + ')' : '') + ': ' + escapeHtml(e.error) + '</li>'; }).join('') +
            '</ul>';
        showResult(errHtml, 'error');
        return;
    }
    if (!parsed.users.length) {
        showResult('No se encontraron usuarios validos.', 'error');
        return;
    }

    var submitBtn = document.getElementById('bulk-create-submit');
    if (submitBtn.disabled) return;
    submitBtn.dataset.busy = '1';
    submitBtn.disabled = true;
    const file = document.getElementById('bulk-import-file');
    file.disabled = true;
    submitBtn.textContent = 'Creando...';

    try {
        var body = { users: parsed.users, assign_extensions: assignExtensions && state.user.role === 'team_admin' ? 'eligible' : assignExtensions };
        if (apiConfigId) body.api_config_id = apiConfigId;
        if (defaultCountry) body.country = defaultCountry;
        const category = form.elements.category_id?.value;
        if (category) body.category_id = Number(category);
        var result = await api('/api/users/bulk', { method: 'POST', body: body });
        if (!submitBtn.isConnected) return;
        var html = '<strong>Creacion completada.</strong> Creados: ' + result.created_count + '.';
        if (assignExtensions && result.created && result.created.length) {
            var assigned = result.created.filter(function(u){ return u.extnumber; });
            if (assigned.length) {
                html += '<br><small>Extensiones asignadas: ' + assigned.map(function(u){ return escapeHtml(u.username) + '→' + escapeHtml(u.extnumber); }).join(', ') + '</small>';
            }
        }
        if (result.error_count > 0) {
            html += ' Errores: ' + result.error_count + '<ul style="margin:6px 0 0;padding-left:18px;">' +
                result.errors.map(function(e) { return '<li>' + escapeHtml(e.username || ('#' + e.index)) + ': ' + escapeHtml(e.error) + '</li>'; }).join('') + '</ul>';
        }
        showResult(html, result.error_count > 0 ? 'error' : 'success');
        deliverBatch(result, submitBtn, resultEl);
        showToast('Usuarios creados: ' + result.created_count, result.error_count > 0 ? 'error' : 'success');
        if (result.created_count > 0) {
            // Refresh user list in background after a short delay
            setTimeout(function() { if (document.getElementById('bulk-selected-count')) renderUsers(document.getElementById('page-content')); }, 800);
        }
    } catch (err) {
        showResult('Error: ' + escapeHtml(err.message), 'error');
    } finally {
        delete submitBtn.dataset.busy;
        submitBtn.disabled = submitBtn.hidden;
        file.disabled = submitBtn.hidden;
        submitBtn.textContent = 'Crear Usuarios';
    }
}

async function handleBulkImport(event) {
    event.preventDefault();
    var fileInput = document.getElementById('bulk-import-file');
    if (!fileInput.files || !fileInput.files.length) { showToast('Selecciona un archivo Excel', 'error'); return; }
    var formData = new FormData();
    formData.append('file', fileInput.files[0]);
    const category = fileInput.form.elements.category_id?.value;
    if (category) formData.append('category_id', category);
    var defaultPwd = document.getElementById('bulk-default-pwd').value.trim();
    if (defaultPwd) formData.append('default_password', defaultPwd);
    var apiConfig = document.getElementById('bulk-api-config');
    if (apiConfig && apiConfig.value) formData.append('api_config_id', apiConfig.value);
    var assignExt = document.getElementById('bulk-assign-ext');
    if (assignExt && assignExt.checked) formData.append('assign_extensions', state.user.role === 'team_admin' ? 'eligible' : 'true');
    var importCountry = document.getElementById('bulk-country');
    // Al importar Administradores de Equipo el pais es obligatorio (default o por fila).
    if (state.user.role === 'admin' && (!importCountry || !importCountry.value)) {
        showToast('Selecciona un pais por defecto para los Administradores de Equipo (o indiquelo por fila)', 'error');
        return;
    }
    if (importCountry && importCountry.value) formData.append('country', importCountry.value);

    var resultEl = document.getElementById('bulk-result');
    var submitBtn = document.getElementById('bulk-create-submit');
    if (submitBtn.disabled) return;
    const label = submitBtn.textContent;
    fileInput.disabled = true;
    submitBtn.dataset.busy = '1';
    submitBtn.disabled = true;
    submitBtn.textContent = 'Importando...';
    resultEl.style.display = 'block';
    resultEl.style.padding = '10px 12px';
    resultEl.style.borderRadius = '8px';
    resultEl.style.fontSize = '13px';
    resultEl.style.background = '#EFF6FF';
    resultEl.style.color = 'var(--text-secondary)';
    resultEl.textContent = 'Procesando archivo...';

    try {
        var data = await api('/api/users/bulk-import', { method:'POST', body:formData });
        if (!submitBtn.isConnected) return;
        var hasErrors = (data.errors || []).length > 0;
        resultEl.style.background = hasErrors ? '#FEF3C7' : '#ECFDF5';
        resultEl.style.color = hasErrors ? '#B45309' : 'var(--success)';
        var html = '<strong>Importacion completada.</strong> Creados: ' + data.created_count + '. Errores: ' + data.error_count + '.';
        if (hasErrors) {
            html += '<ul style="margin:6px 0 0;padding-left:18px;max-height:180px;overflow:auto;">' +
                data.errors.map(function(e) { return '<li>Fila ' + (e.index + 2) + (e.username ? ' (' + escapeHtml(e.username) + ')' : '') + ': ' + escapeHtml(e.error) + '</li>'; }).join('') + '</ul>';
        }
        resultEl.innerHTML = html;
        deliverBatch(data, submitBtn, resultEl);
        showToast('Usuarios creados: ' + data.created_count, hasErrors ? 'error' : 'success');
        if (data.created_count > 0) setTimeout(function() { if (document.getElementById('bulk-selected-count')) renderUsers(document.getElementById('page-content')); }, 800);
    } catch (err) {
        resultEl.style.background = '#FEE2E2';
        resultEl.style.color = 'var(--danger)';
        resultEl.textContent = 'Error: ' + err.message;
        showToast(err.message, 'error');
    } finally {
        delete submitBtn.dataset.busy;
        submitBtn.disabled = submitBtn.hidden;
        fileInput.disabled = submitBtn.hidden;
        submitBtn.textContent = label;
    }
}

async function showBulkPasswordModal() {
    var selected = getSelectedUsers();
    if (!selected.length) { showToast('Selecciona al menos un usuario', 'error'); return; }
    showModal('Cambio Masivo de Contrasena',
        '<form data-batch data-ids="' + JSON.stringify(selected.map(u => u.id)) + '" onsubmit="handleBulkPassword(event)">' +
            '<div class="form-group"><label>Usuarios seleccionados: ' + selected.length + '</label>' +
                '<div style="max-height:120px;overflow:auto;border:1px solid var(--border);border-radius:8px;padding:8px;font-size:13px;">' +
                selected.map(function(u) { return escapeHtml(u.username); }).join('<br>') + '</div>' +
            '</div>' +
            '<div class="form-group" style="background:var(--light-blue-bg);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:13px;color:var(--text-secondary);">' +
                batchHint() +
            '</div>' +
            '<div id="bulk-password-result" style="display:none;margin-bottom:12px;"></div>' +
            '<div class="modal-footer" style="padding:16px 0 0;">' +
                '<button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button>' +
                '<button type="submit" class="btn btn-primary" id="bulk-password-submit">Generar Contrasenas</button>' +
            '</div>' +
        '</form>'
    );
}

function batchText(es, zh) {
    return document.documentElement.lang.startsWith('zh') ? zh : es;
}

function batchHint() {
    return '<small>' + (state.user.userActions?.export === false
        ? batchText('Sin exportación. Indique todas las contraseñas.', '没有导出权限，请为每个账户提供密码。')
        : batchText('Las contraseñas se entregan en Excel. Guarde el archivo en un lugar seguro.', '密码通过 Excel 交付，请妥善保管文件。')) + '</small>';
}

function clearBatch() {
    const form = document.querySelector('#modal-body form[data-batch]');
    if (form) {
        form.dispatchEvent(new Event('discard'));
        form.remove();
    }
}

window.addEventListener('pagehide', clearBatch);

function deliverBatch(result, button, panel) {
    if (!button.isConnected || !(result.created_count || result.updated_count)) return;
    const form = button.form;
    form.reset();
    button.hidden = true;
    button.style.display = 'none';
    form.querySelectorAll('input,select,textarea').forEach(field => field.disabled = true);
    if (!result.xlsx) return;
    const bytes = Uint8Array.from(atob(result.xlsx), c => c.charCodeAt(0));
    delete result.xlsx;
    const url = URL.createObjectURL(new Blob([bytes], {
        type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    }));
    const link = document.createElement('a');
    link.download = 'cuentas_' + new Date().toISOString().replace(/[:.]/g, '-') + '.xlsx';
    link.href = url;
    link.className = 'btn btn-secondary';
    link.textContent = batchText('Descargar Excel', '下载 Excel');
    const hint = document.createElement('p');
    hint.textContent = batchText('Si no se inició la descarga, use el enlace antes de cerrar (2 minutos).',
        '若下载未开始，请在关闭前使用下方链接重试，链接有效期为 2 分钟。');
    panel.append(hint, link);
    const deadline = Date.now() + 120000;
    function discard() {
        clearTimeout(timer);
        URL.revokeObjectURL(url);
        link.remove();
        hint.textContent = batchText('Enlace caducado', '下载链接已过期');
        form.removeEventListener('discard', discard);
    }
    const timer = setTimeout(discard, 120000);
    form.addEventListener('discard', discard);
    link.onclick = e => {
        if (Date.now() >= deadline) { e.preventDefault(); discard(); }
    };
    link.click();
}

async function handleBulkPassword(event) {
    event.preventDefault();
    const button = document.getElementById('bulk-password-submit');
    if (button.disabled) return;
    const panel = document.getElementById('bulk-password-result');
    const ids = JSON.parse(button.form.dataset.ids);
    const path = '/api/users/bulk-password';
    button.disabled = true;
    panel.style.display = 'block';
    try {
        panel.textContent = batchText('Verificando cuentas… ', '正在核对账户… ') + ids.length;
        const preview = await api(path, {method:'POST', body:{ids, preview:true}});
        panel.textContent = '';
        if (!button.isConnected || !confirm(batchText(
            'Se invalidarán las contraseñas y sesiones de estas cuentas. ¿Continuar?',
            '以下账户的原密码和登录会话将失效，确认重置？') + '\n' + preview.usernames.join(', '))) return;
        button.dataset.busy = '1';
        panel.textContent = batchText('Restableciendo contraseñas y preparando Excel… ', '正在重置密码并生成 Excel… ') + ids.length;
        const result = await api(path, {method:'POST', body:{ids, confirmation:preview.confirmation}});
        if (!button.isConnected) return;
        if (!result.xlsx) throw new Error(batchText('Verifique el resultado antes de repetir.', '请先核对操作结果，避免重复重置。'));
        panel.textContent = batchText('Contraseñas actualizadas: ', '已重置密码的账户数：') + result.updated_count;
        deliverBatch(result, button, panel);
    } catch (err) {
        panel.textContent = err.message + (button.dataset.busy ? batchText(
            ' Verifique las cuentas antes de repetir.', ' 请先核对账户，避免重复重置。') : '');
    } finally {
        delete button.dataset.busy;
        button.disabled = button.hidden;
    }
}

async function exportUsers() {
    try {
        const qs = document.getElementById('page-content').dataset.usersQuery;
        if (qs == null) return;
        var response = await fetch('/api/users/export?' + qs, { credentials: 'include' });
        if (!response.ok) {
            var data = await response.json().catch(function() { return {}; });
            throw new Error(data.error || 'Error al exportar');
        }
        var blob = await response.blob();
        var url = window.URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url;
        a.download = 'usuarios_' + new Date().toISOString().slice(0,10) + '.xlsx';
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
// CDR 话单明细 (f1) + 分机话务统计 (f2) - Admin only
// ============================================================
var VOICE_CDR_DIR_LABEL = { '1': '呼入', '2': '呼出' };
var VOICE_CDR_HANGUP_LABEL = { '10040': '主叫挂机', '10041': '被叫挂机' };
var VOICE_CDR_METHOD_LABEL = {
    '0': '任意', '1': '内部分机', '2': '手拨', '3': 'API呼叫',
    '4': '双呼', '5': '预测外呼', '6': 'IVR/群呼'
};

function voiceCdrClock(sec) {
    var s = Number(sec) || 0;
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), s2 = s % 60;
    function p(n) { return (n < 10 ? '0' : '') + n; }
    return p(h) + ':' + p(m) + ':' + p(s2);
}

function setCdrToday() {
    const day = todayLocalStr();
    state.voiceCdr.dateFrom = day + ' 00:00:00';
    state.voiceCdr.dateTo = day + ' 23:59:59';
}

var VOICE_ACCOUNT_HEADERS = ['所属团队', '员工账户'];

function voiceAdminView() {
    return state.user && state.user.role === 'admin';
}

function voiceAccountView() {
    return voiceAdminView() || state.user?.role === 'data_agent';
}

function voiceReportUrl(route, st, params) {
    var qs = new URLSearchParams(params);
    if (voiceAccountView()) {
        if (st.teamId) qs.set('team_id', st.teamId);
        if (st.accountId) qs.set('account_id', st.accountId);
    }
    return (state.user?.role === 'data_agent' ? '/api/agent/voice/' : voiceAdminView() ? '/api/admin/voice/' : '/api/voice/') + route + '?' + qs.toString();
}

function resetVoiceAccounts(st) {
    st.teamId = st.accountId = '';
}

function changeVoiceAccount(key, field, value) {
    var st = state[key];
    st[field] = value;
    if (field === 'teamId') st.accountId = '';
    if (key === 'voiceCdr') st.page = 1;
    var render = {voiceCdr: renderVoiceCdr, voiceCdrStats: renderVoiceCdrStats,
                  voiceSummary: renderExtensionStats}[key];
    render(document.getElementById('page-content'));
}

function voiceSourceNotice(data) {
    if (state.user?.role === 'data_agent') return '<div class="alert alert-info">Solo agentes asignados · Infinity · ' +
        escapeHtml(data.through_ve || '') + ' VE · 仅显示已授权且通话时归属明确的话单 · ' +
        (state.user.permissions.includes('agent-report') ? '<a href="#/agent-report">Resumen de agentes</a>' : '') + '</div>';
    if (data.report_source === 'historical') return '<div class="alert alert-warning">归档开始前的 GetBill 数据，无历史绑定快照。</div>';
    if (data.report_source !== 'archive') return '';
    return '<div class="alert alert-' + (data.partial ? 'warning' : 'info') + '">Infinity 归档 · 已同步至 ' +
        escapeHtml(data.through_ve) + '（委内瑞拉时间，不含该秒）' +
        (data.partial ? '。仅统计已同步部分。' : '') + '</div>';
}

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

function voiceAccountFilters(data, key) {
    if (!voiceAccountView()) return '';
    function select(field, label, choices) {
        var selected = state[key][field] || '';
        var options = Object.entries(choices || {}).sort(function(a, b) {
            return a[1].localeCompare(b[1]);
        });
        if (selected && !options.some(function(pair) { return pair[0] === selected; })) {
            options.push([selected, '当前选择无记录']);
        }
        return '<select class="form-control" aria-label="' + label + '" style="max-width:180px;" onchange="changeVoiceAccount(\'' +
            key + '\',\'' + field + '\',this.value)"><option value="">' + label + '：全部</option>' +
            options.map(function(pair) {
                return '<option value="' + escapeHtml(pair[0]) + '"' + (selected === pair[0] ? ' selected' : '') + '>' +
                    escapeHtml(pair[1]) + '</option>';
            }).join('') + '</select>';
    }
    return select('teamId', '所属团队', data.teams) + select('accountId', '员工账户', data.accounts) +
        '<span class="text-secondary text-sm">按通话开始时的绑定快照显示，换绑分行统计，无快照不推断归属</span>';
}

function voiceAccountCells(row) {
    if (!voiceAccountView()) return '';
    return '<td>' + escapeHtml(row.team || '—') + '</td><td>' +
        escapeHtml(row.account || (row.binding === 'conflict' ? '绑定冲突' : row.binding === 'unknown' ? '无历史快照' : '未匹配')) + '</td>';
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

// CDR 明细页操作列：下载 / 播放录音（按 country + recordfilename 解析短时 URL）
async function voiceCdrRecordingUrl(record, country) {
    var qs = new URLSearchParams();
    if (country) qs.set('country', country);
    qs.set('record', record);
    var d = await api((state.user?.role === 'data_agent' ? '/api/agent/voice/' : '/api/voice/') + 'cdr-recording?' + qs.toString());
    return d.url || '';
}

async function voiceCdrDownloadRecord(record, country) {
    var btn = document.activeElement;
    try {
        var url = await voiceCdrRecordingUrl(record, country);
        if (!url) { showToast('No hay enlace de grabacion', 'error'); return; }
        var response = await fetch(url, { credentials: 'include' });
        var blob = await response.blob();
        var blobUrl = window.URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = blobUrl;
        a.download = 'grabacion_' + (record || 'llamada') + '.mp3';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        window.URL.revokeObjectURL(blobUrl);
    } catch (err) {
        showToast(err.message, 'error');
    }
}

async function voiceCdrPlayRecord(record, country) {
    try {
        var url = await voiceCdrRecordingUrl(record, country);
        if (!url) { showToast('No hay enlace de grabacion', 'error'); return; }
        window.open(url, '_blank');
    } catch (err) {
        showToast(err.message, 'error');
    }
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
                        '<button class="btn btn-secondary btn-sm" title="下载录音" onclick="voiceCdrDownloadRecord(decodeURIComponent(\'' + g + '\'), decodeURIComponent(\'' + c + '\'))">下载</button>' +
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
        CUSTOM_ROLES_CACHE = null;
        hideModal(); showToast('Rol creado', 'success');
        if (state.currentPage === 'role-permissions') renderRolePermissions(document.getElementById('page-content'), role);
    } catch (err) { showToast('Error: ' + err.message, 'error'); }
}

async function deleteRole(role) {
    if (!panelConfirm('Esta seguro de eliminar el rol "' + role + '"?')) return;
    try {
        await api('/api/role-permissions/' + role, { method: 'DELETE' });
        CUSTOM_ROLES_CACHE = null;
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
var _emailSendersBulkResult = null; // last bulk-import result, re-injected after re-render
function refreshConfigPage() {
    var content = document.getElementById('page-content');
    if (_configPageMode === 'unified') { renderUnifiedConfig(content); return; }
    if (state.user.role === 'team_admin') { renderAccessDenied(content); return; }
    renderConfig(content);
}
function refreshEmailConfigPage() {
    var content = document.getElementById('page-content');
    if (_configPageMode === 'unified') { renderUnifiedConfig(content); return; }
    if (_configPageMode === 'email-senders') { renderEmailSendersPage(content); return; }
    renderEmailConfig(content);
}

async function renderConfig(container) {
    if (state.user.role !== 'admin') { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
    container.innerHTML = loadingHtml();
    try {
        var results = await Promise.all([api('/api/config/sms'), api('/api/config/logs'), api('/api/config/auto-clear')]);
        if (state.user.role === 'admin') {
            try {
                var billing = await api('/api/settings/billing');
                results.billing = billing;
            } catch (e) { results.billing = { sms_unit_price: 0 }; }
        }
        var configs = results[0].configs || [];
        var logsData = results[1];
        var anyConfigured = configs.some(function(c) { return c.domain && c.spid && c.api_pwd; });
        var logRows = logsData.logs.length === 0
            ? '<tr><td colspan="4" class="text-center text-secondary" style="padding:24px;">No hay registros</td></tr>'
            : logsData.logs.map(function(l) { return '<tr><td class="text-sm text-secondary">' + formatDate(l.created_at) + '</td><td>' + escapeHtml(l.action) + '</td><td class="text-sm">' + escapeHtml(l.details || '-') + '</td><td><span class="badge ' + (l.status === 'success' ? 'badge-green' : l.status === 'error' ? 'badge-red' : 'badge-gray') + '">' + escapeHtml(l.status) + '</span></td></tr>'; }).join('');

        var initialHtml =
            '<div class="flex-between mb-4"><h1 style="font-size:22px;font-weight:700;">Configuraciones API SMS</h1><button class="btn btn-primary btn-sm" onclick="showAddApiConfig()">+ Nueva Configuracion</button></div>' +
            '<section class="card mb-4" id="sms-audit"></section>' +
            configs.map(_smsConfigCardHtml).join('') +
            '<div class="card mb-4"><div class="card-body"><div style="padding:12px;background:#EFF6FF;border-radius:8px;font-size:13px;color:#1E293B;"><strong>Nota de facturacion:</strong> Se cobran los envíos aceptados, los rechazos comerciales y la espera agotada tras el envío. Los errores de API no consumen saldo ni cupo. <strong>CJK o acentos conservados, 70 caracteres por SMS</strong> (partes largas de 67) e <strong>texto latino sin acentos, 160 por SMS</strong> (partes largas de 153); un texto mezclado se tarifica como espanol/chino. El editor convierte automaticamente los acentos a caracteres ASCII para la transmision, pero la tarifa sigue la regla por idioma.</div></div></div>';

        var html = initialHtml;

        if (state.user.role === 'admin') {
            var price = (results.billing && results.billing.sms_unit_price != null) ? results.billing.sms_unit_price : 0;
            html += '<div class="card mb-4"><div class="card-header"><h2 style="margin:0;">Facturacion por SMS</h2></div><div class="card-body"><p class="text-secondary" style="margin-bottom:16px">Los nuevos SMS se facturan por segmento según el país del canal. Los errores de API no se cobran. Se conservan las tarifas históricas.</p><div style="display:flex;align-items:flex-end;gap:12px;flex-wrap:wrap;"><div style="flex:1;min-width:200px"><label class="form-label">Costo global por defecto (por SMS facturado)</label><input type="number" id="sms-unit-price" class="form-input" value="' + price + '" min="0" step="0.0001" placeholder="0.0000"></div><button class="btn btn-primary" onclick="saveBillingPrice()">Guardar Costo</button></div></div></div>';
        }

        var ac = results[2] || {};
        html += '<div class="card mb-4"><div class="card-header" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;"><div><h2 style="margin:0;">Retencion de contactos</h2><p class="text-secondary" style="margin:4px 0 0;font-size:13px;">La limpieza diaria elimina los contactos vencidos segun la categoria de cada empleado; los empleados sin categoria conservan sus contactos solo 1 dia.</p></div><a class="btn btn-primary btn-sm" href="#/retention">Configurar categorias</a></div><div class="card-body"><div class="mt-1 text-sm" style="display:grid;gap:6px;"><span>Ultima ejecucion: <strong>' + (ac.last_run_at ? escapeHtml(ac.last_run_at) : 'Sin ejecuciones') + '</strong></span><span>Contactos eliminados la ultima vez: <strong>' + (ac.last_run_count || 0) + '</strong></span><span>Estado: <strong>' + escapeHtml(ac.last_run_status || 'pendiente') + '</strong></span></div></div></div>';

        html += '<div class="card"><div class="card-header"><h2>Registros de Actividad</h2></div><div class="table-container"><table><thead><tr><th>Fecha</th><th>Accion</th><th>Detalles</th><th>Estado</th></tr></thead><tbody>' + logRows + '</tbody></table></div></div>';
        container.innerHTML = html;
        mountSmsAudit(container);
    } catch (err) { container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>'; }
}

async function handleSaveApiConfig(event, configId) {
    event.preventDefault(); var form = event.target;
    var price = parseFloat(form.unit_price.value);
    if (isNaN(price) || price < 0) { showToast('Ingrese un costo por SMS valido', 'error'); return; }
    try { await api('/api/config/sms/' + configId, { method: 'PUT', body: { domain: form.domain.value.trim(), spid: form.spid.value.trim(), api_pwd: form.api_pwd.value.trim(), sender_name: form.sender_name.value.trim(), sms_format:form.sms_format.value, sms_prefix:form.sms_format.value==="custom"?form.sms_prefix.value.trim():"", unit_price: price } }); showToast('Configuracion guardada', 'success'); refreshConfigPage(); }
    catch (err) { showToast(err.message, 'error'); }
}

async function testApiConfig(configId) {
    try { var data = await api('/api/config/sms/test', { method: 'POST', body: { config_id: configId } });
        const delta=data.clock_delta;
        const clock=delta==null?smsText('Sin hora HTTP','未返回 HTTP 时间'):smsText('Diferencia estimada','估算时差')+' '+delta+' s';
        const warn=delta!=null && Math.abs(delta)>10;
        showToast(data.message+' · '+clock+(warn?smsText(' · Revise NTP',' · 请检查 NTP'):''),warn?'warning':'success'); }
    catch (err) { showToast(err.message, 'error'); }
}

async function saveBillingPrice() {
    var input = document.getElementById('sms-unit-price');
    if (!input) return;
    var val = parseFloat(input.value);
    if (isNaN(val) || val < 0) { showToast('Ingrese un costo valido', 'error'); return; }
    try {
        await api('/api/settings/billing', { method: 'PUT', body: { sms_unit_price: val } });
        showToast('Costo por SMS guardado', 'success');
        refreshConfigPage();
    } catch (err) { showToast(err.message, 'error'); }
}

async function showAddApiConfig() {
    var name = prompt('Nombre de la configuracion (ej: Mexico, Colombia):');
    if (!name) return;
    var country = prompt('Codigo de pais (ej: MX, CO):');
    if (!country) return;
    try { await api('/api/config/sms', { method: 'POST', body: { name: name.trim(), country: country.trim().toUpperCase(), domain: '', spid: '', api_pwd: '', sender_name: '', unit_price: 0 } }); showToast('Configuracion creada', 'success'); refreshConfigPage(); }
    catch (err) { showToast(err.message, 'error'); }
}

async function deleteApiConfig(configId) {
    if (!panelConfirm('Eliminar esta configuracion?')) return;
    try { await api('/api/config/sms/' + configId, { method: 'DELETE' }); showToast('Configuracion eliminada', 'success'); refreshConfigPage(); }
    catch (err) { showToast(err.message, 'error'); }
}

// ============================================================
// Quick SMS for the embedded Android panel
// ============================================================
let quickSendPhones = [];
const quickIds = new Map(), qsIds = new Map();

function renderQuickSend() {
    const chips = document.getElementById('quick-phone-chips');
    if (chips) {
        chips.innerHTML = quickSendPhones.length
            ? quickSendPhones.map((p, i) => `<span class="chip">${escapeHtml(p)}<button onclick="removeQuickPhone(${i})" aria-label="Quitar">×</button></span>`).join('')
            : '<span class="muted" style="font-size:12px;color:var(--text-secondary)">Sin números seleccionados</span>';
    }
    const count = document.getElementById('quick-count');
    if (count) count.textContent = quickSendPhones.length;
}

function addQuickPhone(phone) {
    const cleaned = String(phone || '').trim();
    if (!cleaned) return;
    if (!quickSendPhones.includes(cleaned)) quickSendPhones.push(cleaned);
    renderQuickSend();
}

function removeQuickPhone(idx) {
    quickIds.delete(quickSendPhones[idx]);
    quickSendPhones.splice(idx, 1);
    renderQuickSend();
}

function onQuickPhoneKey(event) {
    if (event.key === 'Enter' || event.keyCode === 13) {
        event.preventDefault();
        const input = document.getElementById('quick-phone-input');
        if (!input) return;
        const raw = (input.value || '').trim();
        if (!raw) return;
        // If a contact result is highlighted, prefer it; otherwise add typed value(s)
        const results = document.getElementById('quick-contact-results');
        const highlighted = results && results.querySelector('li.hover, li:focus, li[aria-selected="true"]');
        if (highlighted && typeof highlighted.onclick === 'function') {
            highlighted.click();
            return;
        }
        // Split multiple numbers pasted/typed with comma or semicolon
        raw.split(/[;,]/).map(s => s.trim()).filter(Boolean).forEach(addQuickPhone);
        input.value = '';
        if (results) results.innerHTML = '';
        // keep focus for rapid entry
        setTimeout(() => input.focus(), 0);
    }
}

async function onQuickPhoneInput() {
    const input = document.getElementById('quick-phone-input');
    const results = document.getElementById('quick-contact-results');
    if (!input || !results) return;
    const q = input.value.trim();
    results.innerHTML = '';
    if (q.length < 2) return;
    try {
        const data = await api(`/api/contacts?search=${encodeURIComponent(q)}&page=1&per_page=20`);
        if (!input.isConnected || input.value.trim() !== q) return;
        const contacts = (data && data.contacts) || [];
        results.innerHTML = contacts.length
            ? contacts.map(c => `<li data-phone="${escapeHtml(c.phone)}" onclick="pickQuickContact(this.dataset.phone,${Number(c.id)})"><strong>${escapeHtml(c.name || '(Sin nombre)')}</strong><span class="muted">${escapeHtml(c.phone)}</span></li>`).join('')
            : '<li class="muted" style="cursor:default">Sin coincidencias — escribe un número y pulsa "Añadir"</li>';
    } catch (e) {
        results.innerHTML = '<li class="muted" style="cursor:default">Error al buscar contactos</li>';
    }
}

function pickQuickContact(phone, id) {
    quickIds.set(phone,quickIds.has(phone) && quickIds.get(phone)!==id ? null : id);
    addQuickPhone(phone);
    const input = document.getElementById('quick-phone-input');
    if (input) input.value = '';
    const results = document.getElementById('quick-contact-results');
    if (results) results.innerHTML = '';
}

function quickAddManual(ev) {
    if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
    const input = document.getElementById('quick-phone-input');
    if (!input) return;
    const val = input.value.trim();
    if (!val) return;
    const phones = val.split(/[;,]/).map(s => s.trim()).filter(Boolean);
    phones.forEach(addQuickPhone);
    input.value = '';
    const results = document.getElementById('quick-contact-results');
    if (results) results.innerHTML = '';
    // Keep focus for rapid entry
    setTimeout(() => input.focus(), 0);
}

async function submitQuickSend() {
    if (smsSending) return;
    const contentEl = document.getElementById('quick-content');
    if (contentEl) { applySmsInputRules(contentEl); if (contentEl.value.length > SMS_MAX_LEN) contentEl.value = contentEl.value.slice(0, SMS_MAX_LEN); }
    const content = (contentEl?.value || '').trim();
    if (quickSendPhones.length === 0) { showToast('Añade al menos un número', 'error'); return; }
    if (!content) { showToast('Escribe un mensaje', 'error'); return; }
    if (content.length > SMS_MAX_LEN) { showToast('El mensaje no puede superar los ' + SMS_MAX_LEN + ' caracteres', 'error'); return; }
    const sendBtn = document.getElementById('quick-send-btn');
    smsSending = true;
    if (sendBtn) { sendBtn.disabled = true; sendBtn.style.opacity = '0.6'; sendBtn.style.cursor = 'not-allowed'; }
    try {
        const result = await submitSms(quickSendPhones, content, {}, quickSendPhones.map(p=>quickIds.get(p)));
        if (!result) return;
        showSmsSendToast(result, 'Envio procesado');
        if (result.warnings && result.warnings.length) {
            console.warn('SMS warnings:', result.warnings);
        }
        if (typeof loadSmsData === 'function' && (location.hash || '').includes('records')) loadSmsData();
    } catch (e) {
        showToast(e.message || 'Error al enviar', 'error');
    } finally {
        smsSending = false;
        if (sendBtn) { sendBtn.disabled = false; sendBtn.style.opacity = ''; sendBtn.style.cursor = ''; }
    }
}

// ============================================================
// Embedded bubble panel (#/quick-send-embed) and system bubble toggle
// ============================================================
function renderEmbedLogin() {
    document.body.className = 'embed-body';
    document.body.innerHTML =
        '<div class="embed-shell">' +
            '<div class="embed-head">' +
                '<div class="embed-title">Pagoserve SMS</div>' +
                '<button class="embed-close" onclick="MobileNative && MobileNative.closePanel && MobileNative.closePanel()" aria-label="Cerrar">×</button>' +
            '</div>' +
            '<form class="embed-form" onsubmit="embedLogin(event)">' +
                '<label>Usuario<input id="embed-user" type="text" autocomplete="username" required></label>' +
                '<label>Contraseña<input id="embed-pass" type="password" autocomplete="current-password" required></label>' +
                '<button class="btn btn-primary w-full" type="submit">Entrar</button>' +
                '<div id="embed-err" class="embed-err"></div>' +
            '</form>' +
        '</div>';
}

async function embedLogin(ev) {
    ev.preventDefault();
    var u = document.getElementById('embed-user').value.trim();
    var p = document.getElementById('embed-pass').value;
    var err = document.getElementById('embed-err');
    err.textContent = '';
    try {
        await api('/api/auth/login', { method: 'POST', body: { username: u, password: p } });
        var d = await api('/api/auth/me');
        state.user = d.user;
        renderQuickSendEmbed();
    } catch (e) {
        err.textContent = e.message || 'Error al iniciar sesión';
    }
}

function renderQuickSendEmbed() {
    if (WorkWatch.required(state.user)) return;
    if (state.user.role === 'data_agent') {
        window.location.replace('/panel');
        return;
    }
    document.body.className = 'embed-body';
    document.body.innerHTML =
        '<div class="embed-shell">' +
            '<div class="embed-head">' +
                '<div class="embed-title">Envío rápido</div>' +
                '<button class="embed-close" onclick="MobileNative.closePanel && MobileNative.closePanel()" aria-label="Cerrar">×</button>' +
            '</div>' +
            '<div class="embed-body-inner">' +
                '<div class="embed-user">' + escapeHtml(state.user.full_name || state.user.username) + '</div>' +
                '<form class="embed-field" onsubmit="quickAddManual(event)" autocomplete="off">' +
                    '<label for="quick-phone-input" style="margin-bottom:6px;">Buscar contacto o escribir número</label>' +
                    '<div class="embed-input-row">' +
                        '<input id="quick-phone-input" name="phone" type="tel" inputmode="tel" enterkeyhint="done" list="embed-contact-list" placeholder="Nombre o teléfono (pulsa ✓ para añadir)" oninput="onQuickPhoneInput()" onkeydown="onQuickPhoneKey(event)" autocomplete="off" autocapitalize="off" spellcheck="false">' +
                        '<datalist id="embed-contact-list"></datalist>' +
                        '<button type="submit" class="btn btn-secondary">Añadir</button>' +
                    '</div>' +
                '</form>' +
                '<ul id="quick-contact-results" class="quick-results"></ul>' +
                '<div class="chip-row" id="quick-phone-chips"></div>' +
                '<label class="embed-field">Mensaje' +
                    '<textarea id="quick-content" rows="5" maxlength="140" placeholder="Escribe el SMS (sin tildes, max. 140)..." oninput="onQuickContentInput()"></textarea>' +
                '</label>' +
                '<div class="embed-counter"><span id="embed-char-count">0</span>/140 caracteres · <span id="embed-sms-count">1</span> SMS</div>' +
                '<button class="btn btn-primary w-full" id="quick-send-btn" onclick="submitQuickSend()">Enviar SMS</button>' +
            '</div>' +
        '</div>';
    if (state.user.work_watch) WorkWatch.mount(state.user);
    quickSendPhones = [];
    quickIds.clear();
    renderQuickSend();
}

function onQuickContentInput() {
    var ta = document.getElementById('quick-content');
    if (!ta) return;
    applySmsInputRules(ta);
    updateEmbedCounter();
}

function updateEmbedCounter() {
    var ta = document.getElementById('quick-content');
    if (!ta) return;
    var data = localSmsParts(ta.value);
    var cc = document.getElementById('embed-char-count');
    var sc = document.getElementById('embed-sms-count');
    if (cc) cc.textContent = data.char_count;
    if (sc) sc.textContent = data.parts;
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

// ============================================================
// In-app quick SMS sheet (FAB #quick-sms-fab)
// ============================================================
let qsRecipients = [];
let qsContacts = [];

function openQuickSms(prefillPhone) {
    qsRecipients = [];
    qsIds.clear();
    qsContacts = [];
    if (prefillPhone) qsRecipients.push(prefillPhone);
    const overlay = document.getElementById('quick-sms-overlay');
    if (!overlay) return;
    overlay.style.display = 'flex';
    renderQsRecipients();
    renderQsContactList();
    updateQuickSmsCount();
    const phoneInput = document.getElementById('quick-sms-phone');
    if (phoneInput) {
        phoneInput.placeholder = smsText('Número o contacto', '号码或联系人') + ' · ' + smsDialPrefix();
        phoneInput.value = '';
        setTimeout(() => phoneInput.focus(), 200);
    }
}

function closeQuickSms(ev) {
    if (ev && ev.target && ev.target.closest('.quick-sms-sheet')) return;
    const overlay = document.getElementById('quick-sms-overlay');
    if (overlay) overlay.style.display = 'none';
    document.getElementById('quick-sms-contact-list').style.display = 'none';
    document.getElementById('quick-sms-content').value = '';
    qsRecipients = [];
    qsIds.clear();
    qsContacts = [];
}

function renderQsRecipients() {
    const wrap = document.getElementById('quick-sms-chips');
    if (!wrap) return;
    if (qsRecipients.length === 0) {
        wrap.innerHTML = '<span class="muted" style="font-size:12px;color:var(--text-secondary)">Sin destinatarios — escribe un número y pulsa ✓</span>';
        return;
    }
    wrap.innerHTML = qsRecipients.map((p, i) =>
        `<span class="chip">${escapeHtml(p)}<button type="button" onclick="removeQsRecipient(${i})" aria-label="Quitar">×</button></span>`
    ).join('');
}

function removeQsRecipient(i) {
    qsIds.delete(qsRecipients[i]);
    qsRecipients.splice(i, 1);
    renderQsRecipients();
}

function onQsPhoneInput() {
    const input = document.getElementById('quick-sms-phone');
    const list = document.getElementById('quick-sms-contact-list');
    if (!input || !list) return;
    const q = input.value.trim();
    list.style.display = 'none';
    if (q.length < 2) return;
    api(`/api/contacts?search=${encodeURIComponent(q)}&page=1&per_page=20`).then(data => {
        if (!input.isConnected || input.value.trim() !== q) return;
        qsContacts = (data && data.contacts) || [];
        if (!qsContacts.length) { list.style.display = 'none'; return; }
        list.innerHTML = qsContacts.map((c, i) =>
            `<div class="quick-sms-contact-item" onclick="pickQsContactIndex(${i})">
                <strong>${escapeHtml(c.name || '(Sin nombre)')}</strong>
                <span class="muted">${escapeHtml(c.phone)}</span>
            </div>`
        ).join('');
        list.style.display = 'block';
    }).catch(() => { list.style.display = 'none'; });
}

function renderQsContactList() {
    const list = document.getElementById('quick-sms-contact-list');
    if (list) list.style.display = 'none';
}

function pickQsContactIndex(i) {
    const c = qsContacts[i];
    if (!c) return;
    qsIds.set(c.phone,qsIds.has(c.phone) && qsIds.get(c.phone)!==c.id ? null : c.id);
    if (!qsRecipients.includes(c.phone)) qsRecipients.push(c.phone);
    renderQsRecipients();
    const input = document.getElementById('quick-sms-phone');
    if (input) input.value = '';
    const list = document.getElementById('quick-sms-contact-list');
    if (list) list.style.display = 'none';
    if (input) setTimeout(() => input.focus(), 0);
}

function onQsPhoneKey(ev) {
    const input = document.getElementById('quick-sms-phone');
    if (!input) return;
    const list = document.getElementById('quick-sms-contact-list');
    if (ev.key === 'ArrowDown' && list && qsContacts.length) {
        ev.preventDefault();
        const items = list.querySelectorAll('.quick-sms-contact-item');
        if (items.length) items[0].focus && items[0].classList.add('hover');
        return;
    }
    if (ev.key === 'Enter') {
        ev.preventDefault();
        // Prefer a highlighted contact if one is selected
        const hovered = list && list.querySelector('.quick-sms-contact-item.hover');
        if (hovered) { hovered.click(); return; }
        // If exactly one matching contact shown, pick it
        if (list && qsContacts.length === 1 && list.style.display !== 'none') {
            pickQsContactIndex(0);
            return;
        }
        addQsTypedPhone();
    }
}

function addQsTypedPhone() {
    const input = document.getElementById('quick-sms-phone');
    if (!input) return;
    const val = input.value.trim();
    if (!val) return;
    val.split(/[;,]/).map(s => s.trim()).filter(Boolean).forEach(raw => {
        const p = raw;
        if (!qsRecipients.includes(p)) qsRecipients.push(p);
    });
    renderQsRecipients();
    input.value = '';
    const list = document.getElementById('quick-sms-contact-list');
    if (list) list.style.display = 'none';
    setTimeout(() => input.focus(), 0);
}

function updateQuickSmsCount() {
    const ta = document.getElementById('quick-sms-content');
    const cc = document.getElementById('quick-sms-chars');
    if (!ta || !cc) return;
    cc.textContent = ta.value.length;
}

async function submitQuickSms() {
    const ta = document.getElementById('quick-sms-content');
    const content = (ta.value || '').trim();
    const errBox = document.getElementById('quick-sms-error');
    errBox.style.display = 'none';
    if (qsRecipients.length === 0) {
        errBox.textContent = 'Añade al menos un número de teléfono';
        errBox.style.display = 'block';
        return;
    }
    if (!content) {
        errBox.textContent = 'Escribe el mensaje';
        errBox.style.display = 'block';
        return;
    }
    const sendBtn = document.getElementById('quick-sms-send');
    if (smsSending) return;
    smsSending = true;
    sendBtn.disabled = true;
    sendBtn.textContent = 'Enviando...';
    try {
        const result = await submitSms(qsRecipients, content, {}, qsRecipients.map(p=>qsIds.get(p)));
        if (!result) return;
        showSmsSendToast(result, 'Envio procesado');
        closeQuickSms();
        if (typeof loadSmsData === 'function' && (location.hash || '').includes('records')) loadSmsData();
    } catch (e) {
        errBox.textContent = e.message || 'Error al enviar';
        errBox.style.display = 'block';
    } finally {
        smsSending = false;
        sendBtn.disabled = false;
        sendBtn.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Enviar';
    }
}

// Bind once DOM ready
document.addEventListener('DOMContentLoaded', () => {
    const phone = document.getElementById('quick-sms-phone');
    if (phone) {
        phone.addEventListener('input', onQsPhoneInput);
        phone.addEventListener('keydown', onQsPhoneKey);
    }
    // ESC closes the sheet
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') closeQuickSms();
    });
    // If the native system bubble is running, hide the in-app FAB to avoid duplicates.
    if (window.MobileNative && typeof MobileNative.syncInAppFab === 'function') {
        setTimeout(() => MobileNative.syncInAppFab(), 600);
    }
});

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
function mountSmsAudit(container) {
    const host = container.querySelector('#sms-audit');
    if (!host || state.user.role !== 'admin') return;
    const tr = smsText, today = todayLocalStr();
    host.innerHTML = '<div class="card-header"><h3>'+tr('SMS · Canales y conciliación','短信 · 通道与段数对账')+'</h3></div>'+
        '<div class="card-body"><form class="flex gap-2" style="flex-wrap:wrap;align-items:center">'+
        '<label>'+tr('Desde','从')+' <input type="date" name="start" required value="'+today+'"></label>'+
        '<label>'+tr('Hasta','至')+' <input type="date" name="end" required value="'+today+'"></label>'+
        '<button class="btn btn-secondary btn-sm">'+tr('Consultar','查询')+'</button></form>'+
        '<p class="text-secondary mt-2">'+tr(
            'Hora de Venezuela · Solo SMS nuevos. Se comparan envíos aceptados con partes válidas. Diferencia USD = (proveedor − plataforma) × tarifa al enviar. No modifica la liquidación.',
            '按委内瑞拉日期，仅统计升级后新建的短信。只比较已受理且返回有效段数的提交。参考差额 =（供应商段数 − 平台段数）× 提交时平台单价，不调整正式结算。')+
        '</p><div class="mt-3" data-result aria-live="polite"></div></div>';
    const form=host.querySelector('form'), output=host.querySelector('[data-result]');
    let sequence=0;
    async function load() {
        const current=++sequence;
        output.textContent=tr('Consultando…','正在查询…');
        try {
            const params=new URLSearchParams({from:form.elements.start.value,to:form.elements.end.value});
            const report=await api('/api/config/sms/reconciliation?'+params);
            if (!host.isConnected || current!==sequence) return;
            output.replaceChildren();
            const badges=document.createElement('div');
            badges.className='flex gap-2';
            badges.style.flexWrap='wrap';
            for (const ch of report.channels) {
                const badge=document.createElement('span');
                badge.className='badge '+(ch.ready?'badge-green':'badge-yellow');
                badge.textContent='#'+ch.id+' '+ch.name+' · '+(!ch.active?tr('Inactivo','停用'):
                    ch.ready?tr('Configurado','配置齐全'):tr('Configuración incompleta','配置不完整'));
                badges.append(badge);
            }
            const clock=document.createElement('p');
            clock.className='mt-2';
            clock.textContent=tr('Diferencia aplicación/BD','应用与数据库时差')+' '+report.clock_delta+
                ' s · '+tr('El estado local no comprueba la conexión. El botón Probar consulta el reloj HTTP del proveedor.',
                '本地检查不验证连通性。点击通道测试可核对供应商 HTTP 时钟。');
            if (Math.abs(report.clock_delta)>10) clock.className='alert alert-warning';
            output.append(badges,clock);
            if (!report.rows.length) {
                const note=document.createElement('p');
                note.textContent=tr('Sin envíos nuevos en este periodo.','所选日期内暂无新短信。');
                output.append(note);
                return;
            }
            const columns=[
                ['channel_id','Canal','通道'],['country','País','国家'],['attempts','Intentos','提交任务'],
                ['rejected','Rechazados','拒绝'],['uncertain','Pendientes / sin confirmar','待处理或待核实'],
                ['missing','Sin partes','缺少有效段数'],['comparable','Comparables','可比提交'],
                ['platform','Partes locales','平台段数'],['carrier','Partes proveedor','供应商段数'],
                ['mismatches','Diferencias','不一致条数'],['delta_micros','Diferencia USD','参考差额 USD'],
                ['clock_errors','Código 102','时间验证错误 102']];
            const wrap=document.createElement('div');
            wrap.className='table-container mt-3';
            const table=document.createElement('table'), header=table.createTHead().insertRow();
            for(const [,es,zh] of columns) {
                const th=document.createElement('th');
                th.textContent=tr(es,zh);
                header.append(th);
            }
            const body=table.createTBody();
            for(const row of report.rows) {
                const line=body.insertRow();
                for(const [key] of columns) {
                    const cell=line.insertCell();
                    cell.textContent=key==='delta_micros'?(row.comparable?(row[key]/1e6).toFixed(6):'—'):row[key];
                    if (row[key] && ['mismatches','clock_errors','missing'].includes(key)) cell.style.color='#b54708';
                }
            }
            wrap.append(table);
            output.append(wrap);
        } catch(e) { if (current===sequence) output.textContent=e.message; }
    }
    form.onsubmit=e=>{e.preventDefault();load();};
    load();
}

function smsFormatFields(c) {
    const opts={'00':'00 + CC + N',e164:'+CC + N',digits:'CC + N',local:'N',custom:smsText('Prefijo','前缀')+' + CC + N'};
    return '<div class="form-group"><label>'+smsText('Formato del proveedor SMS','短信供应商号码格式')+'</label><select name="sms_format">'+
        Object.entries(opts).map(([key,label])=>'<option value="'+key+'" '+(key===(c.sms_format||'00')?'selected':'')+'>'+label+'</option>').join('')+
        '</select><small>'+smsText('CC = país, N = número nacional','CC 为国家区号，N 为国内号码')+'</small></div>'+
        '<div class="form-group"><label>'+smsText('Prefijo personalizado (solo dígitos)','自定义线路前缀（仅数字）')+
        '</label><input name="sms_prefix" maxlength="12" pattern="[0-9]*" value="'+escapeHtml(c.sms_prefix||'')+'"></div>';
}
function _smsConfigCardHtml(c) {
    var isCfg = c.ready;
    return '<div class="card mb-3"><div class="card-header" style="display:flex;align-items:center;gap:10px;"><h3 translate="no" style="margin:0;">' + escapeHtml(c.name) + ' <span class="badge ' + (c.country === 'MX' ? 'badge-green' : 'badge-blue') + '">' + escapeHtml(c.country) + '</span></h3><span class="badge ' + (c.is_active ? 'badge-green' : 'badge-gray') + '" style="margin-left:auto;">' + (c.is_active ? 'Activa' : 'Inactiva') + '</span></div><div class="card-body"><form onsubmit="handleSaveApiConfig(event, ' + c.id + ')"><div class="form-grid"><div class="form-group"><label>Dominio del Servidor</label><input type="text" name="domain" value="' + escapeHtml(c.domain || '') + '" placeholder="api.infin8linx.com"></div><div class="form-group"><label>Cuenta de Interfaz (SPID)</label><input type="text" name="spid" value="' + escapeHtml(c.spid || '') + '" placeholder="Su cuenta de interfaz"></div><div class="form-group"><label>Contrasena API</label><input type="password" name="api_pwd" value="' + escapeHtml(c.api_pwd || '') + '" placeholder="Contrasena de la API"></div><div class="form-group"><label>Nombre del Remitente</label><input type="text" name="sender_name" value="' + escapeHtml(c.sender_name || '') + '" placeholder="MiEmpresa"></div>' + smsFormatFields(c) + '<div class="form-group"><label>Costo por SMS (' + escapeHtml(c.country || 'pais') + ')</label><input type="number" name="unit_price" value="' + (c.unit_price != null ? c.unit_price : 0) + '" min="0" step="0.0001" placeholder="0.0000"></div></div><div class="flex gap-2 mt-3"><button type="submit" class="btn btn-primary">Guardar</button><button type="button" class="btn btn-secondary" onclick="testApiConfig(' + c.id + ')">Probar</button><button type="button" class="btn btn-danger btn-sm" onclick="deleteApiConfig(' + c.id + ')">Eliminar</button></div></form>' + (isCfg ? '<div class="mt-3"><span class="badge badge-green">API Configurada</span></div>' : '<div class="mt-3"><span class="badge badge-yellow">' + smsText('Envío bloqueado: configuración incompleta','配置不完整，已拦截发送') + '</span></div>') + '</div></div>';
}

// Two provider callback URLs per country (final CDR + realtime status), each
// with its own copy button. Infinity is configured with one per field.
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

async function addVoiceConfigForCountry(country, countryLabel) {
    if (!panelConfirm('Crear la configuracion de Voz (Infinity) para ' + countryLabel + ' (' + country + ')?')) return;
    try {
        await api('/api/config/voice', { method: 'POST', body: { name: countryLabel, country: country.toLowerCase() } });
        showToast('Configuracion de Voz creada', 'success');
        refreshConfigPage();
    } catch (err) { showToast(err.message, 'error'); }
}

async function addSmsConfigForCountry(country, countryLabel) {
    if (!panelConfirm('Crear la configuracion SMS para ' + countryLabel + ' (' + country + ')?')) return;
    try {
        await api('/api/config/sms', { method: 'POST', body: { name: countryLabel, country: country.trim().toUpperCase(), domain: '', spid: '', api_pwd: '', sender_name: '', unit_price: 0 } });
        showToast('Configuracion SMS creada', 'success');
        refreshConfigPage();
    } catch (err) { showToast(err.message, 'error'); }
}

async function renderUnifiedConfig(container) {
    _configPageMode = 'unified';
    if (state.user.role !== 'admin') { container.innerHTML = '<div class="empty-state"><h3>Acceso denegado</h3></div>'; return; }
    container.innerHTML = loadingHtml();
    try {
        var res = await Promise.all([
            api('/api/config/sms'),
            api('/api/config/voice')
        ]);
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
        renderEmailConfig(document.getElementById('unified-email-body'));
    } catch (e) {
        container.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    }
}

// ============================================================
// Voice Config (admin) - one card per country, like API SMS config
// ============================================================
var VOICE_COUNTRY_LABELS = { mx: 'Mexico', co: 'Colombia', pe: 'Peru', ar: 'Argentina' };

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
// Email (Correo empresarial)
// ============================================================
state.emailSend = { mode: 'contacts', contactList: [], filtered: [], selected: new Set(), search: '' };
state.emailRecords = withToday({ page: 1, search: '', status: '', team: '', sender: '' });
state.emailReplies = { page: 1, search: '', unreadOnly: false, expanded: new Set() };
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

async function renderEmailSend(container) {
    container.innerHTML = loadingHtml();
    // Reset compose state so it matches the freshly rendered UI (contacts tab
    // active, empty search, no selection). Previously the mode persisted
    // across visits: after one click on "Por Grupo", re-entering the page
    // showed the contacts tab while state.emailSend.mode stayed 'group', and
    // handleSendEmail then failed with "Selecciona un grupo.".
    state.emailSend = { mode: 'contacts', contactList: [], filtered: [], selected: new Set(), search: '' };
    try {
        var [stats, groupsData, fixedData] = await Promise.all([
            api('/api/email/statistics?refresh=1'),
            api('/api/groups'),
            api('/api/email/fixed-template').catch(function() { return { exists: false, enabled: false, subject: '', body: '' }; }),
            refreshMyQuota()
        ]);
        window._emailFixedTemplate = fixedData || { exists: false, enabled: false, subject: '', body: '' };
        window._emailGroups = groupsData.groups || [];
        var groupOpts = window._emailGroups.map(function(g) {
            return '<option value="' + g.id + '">' + escapeHtml(g.name) + ' (' + g.contact_count + ')</option>';
        }).join('');
        var simBanner = stats.paused
            ? '<div class="alert alert-warning mb-4">Pausado. Los correos pendientes se enviarán al reactivar el servicio. Vuelve a cargar la página cuando esté activo.</div>'
            : stats.configured
            ? '<div class="alert alert-success mb-4">Activo · SMTP</div>'
            : '<div class="alert alert-warning" style="margin-bottom:16px;">El servidor SMTP no esta configurado. Los correos se registraran en <strong>modo simulacion</strong>.' +
              (state.user.role === 'admin' ? ' Configurelo en <a href="#/email-config" style="color:inherit;text-decoration:underline;">Configuracion de Correo</a>.' : ' Pida al administrador que configure el correo empresarial.') + '</div>';

        var fixedTpl = window._emailFixedTemplate || {};
        var tplExists = !!(fixedTpl && (fixedTpl.subject || fixedTpl.body));
        // Template is now OPTIONAL: prefill + lock by default when the admin has
        // enabled it, but the sender may toggle it off to write a free message.
        var fixedEnabled = tplExists && !!(fixedTpl.enabled);
        var fixedBanner = '';
        if (tplExists) {
            fixedBanner = '<div class="alert alert-info" style="margin-bottom:16px;border-color:#93C5FD;background:#EFF6FF;color:#1E3A8A;">' +
                '<strong>' + (fixedEnabled ? 'Plantilla fija activada' : 'Plantilla fija disponible') + '.</strong> ' +
                (fixedEnabled
                    ? 'El asunto y el mensaje se envian con el texto aprobado por el administrador, salvo que desactives la casilla "Usar plantilla fija" para redactar un mensaje libre. (Variables de contacto como {nombre} se completan por cada destinatario.)'
                    : 'Usa la casilla "Usar plantilla fija" para enviar con el texto aprobado, o dejala desactivada para redactar un mensaje libre.') +
                (fixedTpl.updated_by ? ' Configurada por ' + escapeHtml(fixedTpl.updated_by) + '.' : '') +
                '</div>';
        }
        var useFixedAttr = tplExists ? '<label style="display:flex;align-items:center;gap:8px;font-size:13px;font-weight:600;margin:6px 0 2px;"><input type="checkbox" id="email-use-fixed" onchange="toggleEmailFixedTemplateMode()" ' + (fixedEnabled ? 'checked' : '') + '> Usar plantilla fija (texto aprobado)</label>' : '';
        var subjectAttr = (tplExists && fixedEnabled) ? ' disabled readonly aria-readonly="true" style="background:#F1F5F9;color:#334155;cursor:not-allowed;"' : '';
        var bodyAttr = (tplExists && fixedEnabled) ? ' disabled readonly aria-readonly="true" style="background:#F1F5F9;color:#334155;cursor:not-allowed;"' : '';
        var fixedSubject = (tplExists && fixedEnabled) ? escapeHtml(fixedTpl.subject || '') : '';
        var fixedBody = (tplExists && fixedEnabled) ? escapeHtml(fixedTpl.body || '') : '';
        var chipsHtml = fixedEnabled ? '' : variableChips('email-body');

        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Correo Electronico</h1>' +
            simBanner +
            fixedBanner +
            '<div class="stats-grid" style="grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));margin-bottom:20px;">' +
                '<div class="stat-card"><div class="stat-icon blue"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg></div><div class="stat-label">Total enviados</div><div class="stat-value" style="font-size:22px;">' + stats.total + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon green"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="20 6 9 17 4 12"/></svg></div><div class="stat-label">Entregados</div><div class="stat-value" style="font-size:22px;">' + stats.sent + '</div></div>' +
                '<div class="stat-card" style="display:none;"></div>' +
                '<div class="stat-card"><div class="stat-icon amber"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="1" x2="12" y2="23"/><path d="M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg></div><div class="stat-label">Costo facturado</div><div class="stat-value" style="font-size:22px;">' + stats.cost.toFixed(2) + '</div></div>' +
                '<div class="stat-card"><div class="stat-icon" style="background:#FEF2F2;color:#DC2626;"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg></div><div class="stat-label">Fallidos</div><div class="stat-value" style="font-size:22px;">' + stats.failed + '</div></div>' +
                '<div class="stat-card"><div class="stat-label">Tasa de exito</div><div class="stat-value" style="font-size:22px;">' + stats.success_rate + '%</div></div>' +
            '</div>' +
            '<div class="card mb-4"><div class="card-header" style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;"><h2>Nuevo Correo Masivo</h2><a href="#/email-records" class="btn btn-secondary btn-sm">Ver registros</a></div><div class="card-body">' +
                '<div id="email-quota-banner"></div>' +
                '<div class="send-options"><button class="tab active" onclick="switchEmailMode(\'contacts\', this)">Contactos</button><button class="tab" onclick="switchEmailMode(\'group\', this)">Por Grupo</button></div>' +
                '<div id="email-contacts" class="form-group"><label>Destinatarios (solo contactos con correo)</label>' +
                    '<div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;">' +
                      '<input type="text" id="email-contact-search" placeholder="Buscar por nombre, correo o telefono..." autocomplete="off" oninput="filterEmailContactList()" style="flex:1;min-width:220px;">' +
                      '<label class="text-secondary text-sm" style="display:flex;align-items:center;gap:6px;white-space:nowrap;"><input type="checkbox" id="email-select-all" onchange="toggleAllEmailContacts(this)"> Seleccionar visibles</label>' +
                    '</div>' +
                    '<div id="email-contacts-list" class="contact-select-list"></div>' +
                    '<div id="email-contacts-count" class="text-secondary text-sm" style="margin-top:8px;"></div>' +
                '</div>' +
                '<div id="email-group" class="form-group" style="display:none;"><label>Grupo</label><select id="email-group-select" onchange="refreshEmailQuotaUI();refreshEmailSenderPreview()"><option value="">-- Seleccione --</option>' + groupOpts + '</select><small class="text-secondary">Se enviara a todos los contactos del grupo que tengan correo registrado.</small></div>' +
                '<div id="email-sender-preview" style="margin:4px 0 16px;"></div>' +
                useFixedAttr +
                '<div class="form-group mt-3"><label>Asunto *' + (fixedEnabled ? ' <span style="font-weight:400;color:#1D4ED8;">(plantilla fija)</span>' : '') + '</label><input type="text" id="email-subject" maxlength="500"' + subjectAttr + ' value="' + fixedSubject + '" placeholder="Ej: Tu estado de cuenta / Recordatorio de pago"></div>' +
                '<div class="form-group"><label>Mensaje *' + (fixedEnabled ? ' <span style="font-weight:400;color:#1D4ED8;">(plantilla fija)</span>' : '') + '</label><textarea id="email-body" rows="8"' + bodyAttr + ' placeholder="Estimado {nombre}, le recordamos que...">' + fixedBody + '</textarea><div class="var-chips" id="email-var-chips">' + chipsHtml + '</div><small class="text-secondary">Variables por contacto: {nombre}, {telefono}, {app_name}, {amount}, {discount}, {payment_link}. Los saltos de linea se conservan.' + (fixedEnabled ? ' La reduccion de enlaces y el texto fijo los aplica el servidor.' : '') + '</small></div>' +
                '<div id="email-error" class="alert alert-error" style="display:none;"></div>' +
                '<div style="display:flex;gap:8px;margin-top:8px;align-items:center;"><button class="btn btn-primary" id="email-send-btn" ' + (stats.paused ? 'disabled data-paused="1"' : '') + ' onclick="handleSendEmail()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg> Enviar Correo(s)</button><span id="email-send-hint" class="text-secondary text-sm"></span></div>' +
            '</div></div>';

        loadEmailContactsForSelection();
    } catch (err) {
        container.innerHTML = '<div class="empty-state"><h3>Error</h3><p>' + escapeHtml(err.message) + '</p></div>';
    }
}

function toggleEmailFixedTemplateMode() {
    var cb = document.getElementById('email-use-fixed');
    var tpl = window._emailFixedTemplate || {};
    var subjEl = document.getElementById('email-subject');
    var bodyEl = document.getElementById('email-body');
    var chips = document.getElementById('email-var-chips');
    if (!subjEl || !bodyEl) return;
    var on = !!(cb && cb.checked);
    var lockAttrs = { disabled: true, readOnly: true, background: '#F1F5F9', color: '#334155', cursor: 'not-allowed' };
    if (on) {
        // Before locking with the fixed text, back up a free-form draft the
        // sender may have typed (only when it differs from the template), so
        // un-checking the switch restores their work instead of losing it.
        var curSubj = subjEl.value || '';
        var curBody = bodyEl.value || '';
        if (!window._emailDraftBackup &&
            (curSubj !== (tpl.subject || '') || curBody !== (tpl.body || ''))) {
            window._emailDraftBackup = { subject: curSubj, body: curBody };
        }
        subjEl.disabled = true; subjEl.readOnly = true;
        subjEl.style.background = lockAttrs.background; subjEl.style.color = lockAttrs.color; subjEl.style.cursor = lockAttrs.cursor;
        subjEl.value = tpl.subject || '';
        bodyEl.disabled = true; bodyEl.readOnly = true;
        bodyEl.style.background = lockAttrs.background; bodyEl.style.color = lockAttrs.color; bodyEl.style.cursor = lockAttrs.cursor;
        bodyEl.value = tpl.body || '';
        if (chips) chips.innerHTML = '';
    } else {
        subjEl.disabled = false; subjEl.readOnly = false;
        subjEl.style.background = ''; subjEl.style.color = ''; subjEl.style.cursor = '';
        bodyEl.disabled = false; bodyEl.readOnly = false;
        bodyEl.style.background = ''; bodyEl.style.color = ''; bodyEl.style.cursor = '';
        // Restore the draft the sender was writing before switching to the
        // fixed template (if any); otherwise keep the current content.
        if (window._emailDraftBackup) {
            subjEl.value = window._emailDraftBackup.subject;
            bodyEl.value = window._emailDraftBackup.body;
            window._emailDraftBackup = null;
        }
        if (chips) chips.innerHTML = variableChips('email-body');
    }
}

function refreshEmailQuotaUI() {
    var n = 0;
    if (state.emailSend.mode === 'contacts') {
        n = state.emailSend.selected.size;
    } else {
        var sel = document.getElementById('email-group-select');
        var gid = sel ? sel.value : '';
        var g = (window._emailGroups || []).find(function(x) { return String(x.id) === String(gid); });
        if (g) n = g.contact_count || 0;
    }
    applyQuotaUI('email', 'email-quota-banner', 'email-send-btn', n);
}

function switchEmailMode(mode, btn) {
    state.emailSend.mode = mode;
    document.querySelectorAll('#email-contacts, #email-group').forEach(function(el) { el.style.display = 'none'; });
    var target = document.getElementById('email-' + mode);
    if (target) target.style.display = 'block';
    if (btn && btn.parentNode) btn.parentNode.querySelectorAll('.tab').forEach(function(t) { t.classList.remove('active'); });
    if (btn) btn.classList.add('active');
    updateEmailCount();
}

async function loadEmailContactsForSelection() {
    var list = document.getElementById('email-contacts-list');
    if (!list) return;
    list.innerHTML = '<p class="text-secondary">Cargando contactos...</p>';
    try {
        var data = await api('/api/contacts?picker=email');
        if (!list.isConnected) return;
        state.emailSend.contactList = (data.contacts || []).filter(function(c) { return c.email && c.email.trim(); });
        renderEmailContactList();
    } catch (e) {
        list.innerHTML = '<p class="text-secondary">Error al cargar contactos: ' + escapeHtml(e.message || '') + '</p>';
    }
}

function filterEmailContactList() {
    state.emailSend.search = (document.getElementById('email-contact-search') || {}).value || '';
    renderEmailContactList();
}

function renderEmailContactList() {
    var list = document.getElementById('email-contacts-list');
    if (!list) return;
    var q = (state.emailSend.search || '').toLowerCase();
    var items = state.emailSend.contactList.filter(function(c) {
        if (!q) return true;
        return (c.name || '').toLowerCase().indexOf(q) >= 0 ||
               (c.email || '').toLowerCase().indexOf(q) >= 0 ||
               (c.phone || '').toLowerCase().indexOf(q) >= 0;
    });
    state.emailSend.filtered = items;
    if (!items.length) {
        list.innerHTML = '<p class="text-secondary">No hay contactos con correo que coincidan.</p>';
    } else {
        list.innerHTML = items.map(function(c) {
            var ck = state.emailSend.selected.has(c.id) ? ' checked' : '';
            return '<label class="contact-select-item"><input type="checkbox" value="' + c.id + '"' + ck + ' onchange="toggleEmailContact(' + c.id + ', this.checked)"><span><strong>' + escapeHtml(c.name || '(Sin nombre)') + '</strong> <span class="text-secondary">' + escapeHtml(c.email) + '</span></span></label>';
        }).join('');
    }
    var all = document.getElementById('email-select-all');
    if (all) all.checked = items.length > 0 && items.every(function(c) { return state.emailSend.selected.has(c.id); });
    updateEmailCount();
}

function toggleEmailContact(id, checked) {
    if (checked) state.emailSend.selected.add(id);
    else state.emailSend.selected.delete(id);
    updateEmailCount();
}

function toggleAllEmailContacts(cb) {
    state.emailSend.filtered.forEach(function(c) {
        if (cb.checked) state.emailSend.selected.add(c.id);
        else state.emailSend.selected.delete(c.id);
    });
    renderEmailContactList();
}

function updateEmailCount() {
    var el = document.getElementById('email-contacts-count');
    var hint = document.getElementById('email-send-hint');
    var n = state.emailSend.mode === 'group' ? null : state.emailSend.selected.size;
    if (el) el.textContent = state.emailSend.mode === 'contacts' ? (n + ' contacto(s) seleccionado(s)') : '';
    if (hint) hint.textContent = state.emailSend.mode === 'contacts' ? (n + ' destinatario(s)') : '';
    refreshEmailQuotaUI();
    refreshEmailSenderPreview();
}

// Sender preview: shows which From mailbox(es) the current selection will use
// (per-APP mapping vs default), debounced + stale-response guarded.
var _emailPreviewTimer = null;
var _emailPreviewSeq = 0;
function refreshEmailSenderPreview() {
    clearTimeout(_emailPreviewTimer);
    _emailPreviewTimer = setTimeout(doEmailSenderPreview, 400);
}

async function doEmailSenderPreview() {
    var box = document.getElementById('email-sender-preview');
    if (!box) return;
    var payload;
    if (state.emailSend.mode === 'group') {
        var gid = (document.getElementById('email-group-select') || {}).value;
        if (!gid) { box.innerHTML = ''; return; }
        payload = { mode: 'group', group_id: parseInt(gid, 10) };
    } else {
        var ids = Array.from(state.emailSend.selected);
        if (!ids.length) { box.innerHTML = ''; return; }
        payload = { mode: 'contacts', contact_ids: ids };
    }
    var seq = ++_emailPreviewSeq;
    box.innerHTML = '<div class="text-secondary text-sm" style="padding:10px 12px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;">Calculando remitente(s)...</div>';
    try {
        var d = await api('/api/email/sender-preview', { method: 'POST', body: payload });
        if (seq !== _emailPreviewSeq) return;
        var rows = (d.senders || []).map(function(s) {
            var label = s.from_name
                ? (escapeHtml(s.from_name) + ' &lt;' + escapeHtml(s.from_email) + '&gt;')
                : escapeHtml(s.from_email || '(sin remitente)');
            var tag = s.is_default ? ' <span style="font-size:11px;background:#E2E8F0;color:#475569;border-radius:6px;padding:1px 6px;">predeterminado</span>' : '';
            var apps = (s.apps || []).slice(0, 6).map(function(a) {
                return '<span style="font-size:11px;background:#EFF6FF;color:#1D4ED8;border-radius:6px;padding:1px 6px;">' + escapeHtml(a.app_name) + ' x' + a.count + '</span>';
            }).join(' ');
            var more = (s.apps || []).length > 6 ? ' <span class="text-secondary" style="font-size:11px;">+' + (s.apps.length - 6) + '</span>' : '';
            return '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:3px 0;">' +
                   '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#2563EB" stroke-width="2" style="flex:none;"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"/><polyline points="22,6 12,13 2,6"/></svg>' +
                   '<strong style="font-size:13px;">' + label + '</strong>' + tag +
                   '<span class="text-secondary" style="font-size:12px;">- ' + s.count + ' destinatario(s)</span>' +
                   '<span style="display:inline-flex;gap:4px;flex-wrap:wrap;">' + apps + more + '</span></div>';
        }).join('');
        var extra = '';
        if ((d.unmatched_apps || []).length) {
            var names = d.unmatched_apps.slice(0, 8).map(function(a) { return escapeHtml(a.app_name); }).join(', ');
            extra += '<div style="margin-top:8px;font-size:12px;color:#B45309;">APP sin remitente propio (usaran el predeterminado): ' + names +
                     (d.unmatched_apps.length > 8 ? ' +' + (d.unmatched_apps.length - 8) : '') + '</div>';
        }
        if (d.suppressed > 0) {
            extra += '<div style="margin-top:4px;font-size:12px;color:#64748B;">' + d.suppressed + ' destinatario(s) en lista de supresion se omitiran.</div>';
        }
        box.innerHTML = '<div style="padding:10px 12px;background:#F8FAFC;border:1px solid #E2E8F0;border-radius:10px;">' +
            '<div style="font-size:12px;font-weight:600;color:#334155;margin-bottom:4px;">Remitente(s) de este envio - ' + d.total + ' destinatario(s)</div>' +
            rows + extra + '</div>';
    } catch (e) {
        if (seq !== _emailPreviewSeq) return;
        box.innerHTML = '';
    }
}

async function handleSendEmail() {
    var fixedTpl = window._emailFixedTemplate || {};
    var useFixedCb = document.getElementById('email-use-fixed');
    // Template is OPTIONAL: only used when the sender keeps the switch on.
    var fixedEnabled = !!(useFixedCb && useFixedCb.checked) && !!(fixedTpl.subject) && !!(fixedTpl.body);
    var subject = fixedEnabled ? fixedTpl.subject : ((document.getElementById('email-subject') || {}).value || '');
    var body = fixedEnabled ? fixedTpl.body : ((document.getElementById('email-body') || {}).value || '');
    var errEl = document.getElementById('email-error');
    errEl.style.display = 'none';
    if (!subject.trim() || !body.trim()) {
        errEl.textContent = 'El asunto y el mensaje son obligatorios.';
        errEl.style.display = 'block';
        return;
    }
    var payload = { subject: subject, body: body, use_fixed_template: !!fixedEnabled };
    if (state.emailSend.mode === 'group') {
        var gid = (document.getElementById('email-group-select') || {}).value;
        if (!gid) { errEl.textContent = 'Selecciona un grupo.'; errEl.style.display = 'block'; return; }
        payload.mode = 'group'; payload.group_id = parseInt(gid, 10);
    } else {
        var ids = Array.from(state.emailSend.selected);
        if (!ids.length) { errEl.textContent = 'Selecciona al menos un contacto con correo.'; errEl.style.display = 'block'; return; }
        payload.mode = 'contacts'; payload.contact_ids = ids;
    }
    var btn = document.getElementById('email-send-btn');
    var sendCount = payload.mode === 'group'
        ? ((window._emailGroups || []).find(function(x) { return String(x.id) === String(payload.group_id); }) || {}).contact_count || 0
        : payload.contact_ids.length;
    if (quotaExceeded('email', sendCount)) {
        errEl.textContent = 'Superas el limite diario de correos (' + state.myQuota.email.used + '/' + state.myQuota.email.limit + ' ya enviados). Quita destinatarios.';
        errEl.style.display = 'block';
        return;
    }
    var n = payload.mode === 'group' ? 'del grupo' : (payload.contact_ids.length + ' contacto(s)');
    if (!panelConfirm('Enviar correo a ' + n + '?')) return;
    btn.disabled = true; var originalHTML = btn.innerHTML; btn.innerHTML = 'Encolando...';
    try {
        var res = await api('/api/email/send', { method: 'POST', body: payload });
        state.emailSend.selected.clear();
        // A send finalizes the draft: clear any fixed-template switch backup
        // so a later toggle never resurrects an already-sent draft.
        window._emailDraftBackup = null;
        if (fixedEnabled) {
            // Fixed template is read-only and never cleared between sends.
            document.getElementById('email-subject').value = fixedTpl.subject || '';
            document.getElementById('email-body').value = fixedTpl.body || '';
        } else {
            document.getElementById('email-subject').value = '';
            document.getElementById('email-body').value = '';
        }
        renderEmailContactList();
        await refreshMyQuota();
        refreshEmailQuotaUI();
        if (res.job_id && !res.simulated) {
            showToast((res.message || 'Correos encolados') + ' El envio continua en segundo plano.', 'success');
            pollEmailJob(res.job_id);
        } else {
            showToast(res.message || 'Correos enviados', 'success');
        }
    } catch (e) {
        errEl.textContent = e.message || 'Error al enviar';
        errEl.style.display = 'block';
    } finally {
        btn.disabled = false; btn.innerHTML = originalHTML;
        refreshEmailQuotaUI();
    }
}

async function handleSaveFixedTemplate() {
    var errEl = document.getElementById('ft-msg');
    var subject = (document.getElementById('ft-subject') || {}).value || '';
    var body = (document.getElementById('ft-body') || {}).value || '';
    var enabled = !!((document.getElementById('ft-enabled') || {}).checked);
    errEl.innerHTML = '';
    if (enabled && (!subject.trim() || !body.trim())) {
        errEl.innerHTML = '<div class="alert alert-error">Asunto y mensaje son obligatorios para activar la plantilla fija.</div>';
        return;
    }
    errEl.innerHTML = '<div class="text-secondary text-sm">Guardando...</div>';
    try {
        var res = await api('/api/email/fixed-template', { method: 'POST', body: { enabled: enabled, subject: subject, body: body } });
        window._emailFixedTemplate = { enabled: enabled, subject: subject, body: body, updated_by: (window._emailFixedTemplate || {}).updated_by || '' };
        errEl.innerHTML = '<div class="alert alert-success">' + escapeHtml(res.message || 'Guardado') + '</div>';
    } catch (e) {
        errEl.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message || 'Error al guardar') + '</div>';
    }
}

// Poll a queued bulk-email job and surface its live progress in a toast.
var emailJobTimers = {};
function pollEmailJob(jobId) {
    if (emailJobTimers[jobId]) return;
    var tick = async function () {
        try {
            var data = await api('/api/email/jobs/' + jobId);
            var j = data.job || {};
            var done = (j.sent || 0) + (j.failed || 0);
            var pct = j.progress != null ? j.progress : 0;
            var label = 'Enviando correos: ' + done + '/' + j.total + ' (' + pct + '%)';
            showToast(label + (j.failed ? '  · fallidos: ' + j.failed : ''), j.failed ? 'warning' : 'info');
            if (j.status === 'completed' || j.status === 'completed_with_errors' || j.status === 'failed') {
                clearInterval(emailJobTimers[jobId]); delete emailJobTimers[jobId];
                showToast((j.status === 'completed' ? 'Envio completado: ' : 'Envio terminado con errores: ') +
                    (j.sent || 0) + ' enviados, ' + (j.failed || 0) + ' fallidos' +
                    (j.suppressed ? ', ' + j.suppressed + ' suprimidos' : ''),
                    j.failed ? 'warning' : 'success');
                if (state.currentPage === 'email-records') loadEmailRecords();
            }
        } catch (e) {
            clearInterval(emailJobTimers[jobId]); delete emailJobTimers[jobId];
        }
    };
    tick();
    emailJobTimers[jobId] = setInterval(tick, 4000);
}

async function renderEmailRecords(container, opts) {
    state.emailRecordsScope = (opts && opts.scope) || 'own';
    state.emailRecordsTitle = (opts && opts.title) || 'Mis Registros de Correo';
    if (state.emailRecordsShowFilters !== (state.emailRecordsScope === 'team')) state.emailRecords.page = 1;
    state.emailRecordsShowFilters = state.emailRecordsScope === 'team';
    container.innerHTML = loadingHtml();
    const pending = container.firstElementChild;
    let filters = {};
    if (state.emailRecordsShowFilters) {
        try {
            filters = await loadRecordsFilters(state.emailRecords.team);
        } catch (e) {
            if (pending.isConnected) container.innerHTML = '<p>' + escapeHtml(e.message) + '</p>';
            return;
        }
        if (!pending.isConnected) return;
        if (!validRecordsSelection(filters, state.emailRecords.team, state.emailRecords.sender)) {
            return renderAccessDenied(container);
        }
    }
    var teamOpts = filters.teams || [];
    var senderOpts = filters.accounts || [];
    var filterHtml = state.emailRecordsShowFilters
        ? '<select onchange="handleEmailRecordTeam(this.value)"><option value="">Todos los equipos</option>' + teamOpts.map(function(t) { return '<option value="' + t.id + '"' + (String(state.emailRecords.team) === String(t.id) ? ' selected' : '') + '>' + escapeHtml(t.label) + '</option>'; }).join('') + '</select>' +
          '<select onchange="handleEmailRecordSender(this.value)"><option value="">Todas las cuentas</option>' + senderOpts.map(function(a) { return '<option value="' + a.id + '"' + (String(state.emailRecords.sender) === String(a.id) ? ' selected' : '') + '>' + escapeHtml(a.label) + '</option>'; }).join('') + '</select>'
        : '';
    container.innerHTML =
        '<h1 class="mb-4" style="font-size:22px;font-weight:700;">' + escapeHtml(state.emailRecordsTitle) + '</h1>' +
        '<div class="card"><div class="card-body" style="padding-bottom:0;"><div class="toolbar" style="display:flex;gap:8px;flex-wrap:wrap;">' +
            filterHtml +
            '<input type="text" class="search-input" placeholder="Buscar correo, nombre o asunto..." value="' + escapeHtml(state.emailRecords.search) + '" onkeydown="if(event.key===\'Enter\')triggerEmailRecordSearch()" style="flex:1;min-width:200px;">' +
            '<button class="btn btn-primary btn-sm" onclick="triggerEmailRecordSearch()">Buscar</button>' +
            '<select onchange="handleEmailRecordStatus(this.value)"><option value="">Todos los estados</option><option value="sent"' + (state.emailRecords.status === 'sent' ? ' selected' : '') + '>Enviado</option><option value="pending"' + (state.emailRecords.status === 'pending' ? ' selected' : '') + '>Pendiente</option><option value="simulated"' + (state.emailRecords.status === 'simulated' ? ' selected' : '') + '>Simulado</option><option value="failed"' + (state.emailRecords.status === 'failed' ? ' selected' : '') + '>Fallido</option><option value="suppressed"' + (state.emailRecords.status === 'suppressed' ? ' selected' : '') + '>Suprimido</option></select>' +
            '<input type="date" lang="es" value="' + state.emailRecords.dateFrom + '" onchange="handleEmailRecordDateFrom(this.value)">' +
            '<input type="date" lang="es" value="' + state.emailRecords.dateTo + '" onchange="handleEmailRecordDateTo(this.value)">' +
            '<button class="btn btn-primary btn-sm" onclick="setEmailRecordsToday()">Hoy</button>' +
            '<button class="btn btn-secondary btn-sm" onclick="clearEmailRecordFilters()">Limpiar</button>' +
        '</div></div><div id="email-records-body"><div class="text-center text-secondary" style="padding:24px;">Cargando...</div></div></div>';
    loadEmailRecords();
}

function handleEmailRecordTeam(team) { state.emailRecords.team = team; state.emailRecords.sender = ''; state.emailRecords.page = 1; navigateRefreshSafe(); }
function handleEmailRecordSender(sender) { state.emailRecords.sender = sender; state.emailRecords.page = 1; loadEmailRecords(); }

function emailRecordQuery() {
    var s = state.emailRecords;
    var p = new URLSearchParams();
    p.set('page', s.page); p.set('per_page', 20);
    p.set('scope', state.emailRecordsScope || 'own');
    if (s.search) p.set('search', s.search);
    if (s.status) p.set('status', s.status);
    if (s.dateFrom) p.set('date_from', s.dateFrom);
    if (s.dateTo) p.set('date_to', s.dateTo);
    if (state.emailRecordsShowFilters && s.team) p.set('team', s.team);
    if (state.emailRecordsShowFilters && s.sender) p.set('sender', s.sender);
    return p.toString();
}

async function loadEmailRecords() {
    var body = document.getElementById('email-records-body');
    if (!body) return;
    body.innerHTML = loadingHtml();
    const pending = body.firstElementChild;
    const query = emailRecordQuery();
    const team = state.emailRecordsShowFilters;
    try {
        var data = await api('/api/email/records?' + query);
        if (!pending.isConnected) return;
        var labels = { sent: ['Enviado', 'badge-green'], simulated: ['Simulado', 'badge-blue'], failed: ['Fallido', 'badge-red'], pending: ['Pendiente', 'badge-yellow'], suppressed: ['Suprimido', 'badge-gray'] };
        var rows = (data.records || []).map(function(r) {
            var lb = labels[r.status] || [r.status, 'badge-gray'];
            var dt = formatDate(r.created_at);
            var err = r.error_msg ? '<div class="text-secondary text-sm" style="color:#DC2626;">' + escapeHtml(r.error_msg) + '</div>' : '';
            var appCell = r.app_name ? escapeHtml(r.app_name) : '<span class="text-secondary">-</span>';
            var fromCell = r.from_email ? escapeHtml(r.from_email) : '<span class="text-secondary">-</span>';
            return '<tr><td style="white-space:nowrap;">' + dt + '</td>' + (team ? '<td>' + escapeHtml(r.sender_username || '-') + '</td>' : '') + '<td>' + appCell + '</td><td>' + fromCell + '</td><td>' + escapeHtml(r.recipient_email) + '</td><td>' + escapeHtml(r.contact_name || '-') + '</td><td>' + escapeHtml(r.subject || '') + '</td><td><span class="badge ' + lb[1] + '">' + lb[0] + '</span>' + err + '</td></tr>';
        }).join('');
        if (!rows) rows = '<tr><td colspan="' + (team ? 8 : 7) + '" class="text-center text-secondary" style="padding:24px;">Sin registros.</td></tr>';
        const csv = team && data.can_export ? recordsExportButton('email', query) : '';
        body.innerHTML = csv + '<div class="table-container"><table><thead><tr><th>Fecha</th>' +
            (team ? '<th>Usuario</th>' : '') + '<th>APP</th><th>Remitente</th><th>Correo</th><th>Nombre</th><th>Asunto</th><th>Estado</th></tr></thead><tbody>' +
            rows + '</tbody></table></div>' + recordsPagination(data, 'emailRecords');
    } catch (e) {
        if (!pending.isConnected) return;
        body.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    }
}

function triggerEmailRecordSearch() {
    var input = document.querySelector('#email-records-body') ? document.querySelector('.toolbar .search-input') : null;
    state.emailRecords.search = input ? input.value.trim() : state.emailRecords.search;
    state.emailRecords.page = 1;
    loadEmailRecords();
}
function handleEmailRecordStatus(v) { state.emailRecords.status = v; state.emailRecords.page = 1; loadEmailRecords(); }
function handleEmailRecordDateFrom(v) { state.emailRecords.page = 1; if (changeReportDay(state.emailRecords, true, v)) navigateRefreshSafe(); else loadEmailRecords(); }
function handleEmailRecordDateTo(v) { state.emailRecords.page = 1; if (changeReportDay(state.emailRecords, false, v)) navigateRefreshSafe(); else loadEmailRecords(); }
function setEmailRecordsToday() { state.emailRecords.dateFrom = todayLocalStr(); state.emailRecords.dateTo = todayLocalStr(); state.emailRecords.page = 1; navigateRefreshSafe(); }
function clearEmailRecordFilters() { state.emailRecords = { page: 1, search: '', status: '', dateFrom: '', dateTo: '', team: '', sender: '' }; navigateRefreshSafe(); }
// Re-render current records page after a filter reset/today action
function navigateRefreshSafe() {
    var c = document.getElementById('page-content');
    var h = (location.hash || '');
    if (h.indexOf('email-records-team') >= 0) renderEmailRecords(c, { scope: 'team', title: 'Registros de Correo del Equipo' });
    else if (h.indexOf('email-records') >= 0) renderEmailRecords(c);
    else loadEmailRecords();
}

// ============================================================
// Email Replies (Inbox)
// ============================================================
let repliesSequence = 0;
async function loadEmailReplies() {
    const seq = ++repliesSequence;
    var st = state.emailReplies;
    var p = new URLSearchParams({ page: st.page || 1, per_page: 20 });
    if (st.search) p.set('search', st.search);
    if (st.unreadOnly) p.set('unread_only', '1');
    try {
        var data = await api('/api/email/replies?' + p.toString());
        if (seq !== repliesSequence || state.currentPage !== 'email-replies') return;
        state.emailRepliesData = data;
        renderEmailReplies(document.getElementById('page-content'));
    } catch (e) { showToast(e.message, 'error'); }
}

function renderEmailReplies(container) {
    var st = state.emailReplies;
    var data = state.emailRepliesData || { replies: [], page: 1, total_pages: 1, total: 0, unread: 0 };
    var rows = data.replies || [];
    var rowHtml = rows.map(function(r) {
        var open = st.expanded.has(r.id);
        var unreadCls = r.is_read ? '' : ' reply-unread';
        var bodyEsc = escapeHtml(r.body_text || '').replace(/\n/g, '<br>');
        var detail = open ? `<tr class="reply-detail-row"><td colspan="6"><div class="reply-detail">
            <div class="reply-meta-line">
              <span><strong>De:</strong> ${escapeHtml(r.from_name || '')} &lt;${escapeHtml(r.sender_email)}&gt;</span>
              <span><strong>Asunto:</strong> ${escapeHtml(r.subject || '(sin asunto)')}</span>
            </div>
            ${r.original_subject ? `<div class="reply-meta-line"><strong>Correo original:</strong> ${escapeHtml(r.original_subject)}${r.original_created_at ? ' · ' + formatDate(r.original_created_at) : ''}</div>` : ''}
            ${r.original_from_email ? `<div class="reply-meta-line"><strong>Enviado desde:</strong> ${escapeHtml(r.original_from_email)}${r.original_app_name ? ' <span class="badge">' + escapeHtml(r.original_app_name) + '</span>' : ''}${r.sent_by_username ? ' · por ' + escapeHtml(r.sent_by_username) : ''}</div>` : ''}
            <div class="reply-contact-block" id="reply-contact-panel-${r.id}" data-replyid="${r.id}">
              <div class="text-muted text-sm">Cargando contacto...</div>
            </div>
            <div class="reply-body">${bodyEsc || '<em>(sin contenido)</em>'}</div>
          </div></td></tr>` : '';
        return `<tr class="reply-row${unreadCls}" onclick="toggleReply(${r.id})">
            <td>${r.is_read ? '' : '<span class="unread-dot" title="Sin leer"></span>'}</td>
            <td>${escapeHtml(r.from_name || r.sender_email)}</td>
            <td>${escapeHtml(r.sender_email)}</td>
            <td class="reply-subject-cell">${escapeHtml(r.subject || '(sin asunto)')}</td>
            <td>${formatDate(r.received_at)}</td>
            <td class="reply-arrow-cell">${open ? '&#9650;' : '&#9660;'}</td>
        </tr>` + detail;
    }).join('');

    container.innerHTML = `
    <div class="d-flex justify-between align-center mb-3">
        <h2>Respuestas de Correo</h2>
        <span class="text-muted">${data.unread || 0} sin leer</span>
    </div>
    <div class="card mb-3">
        <div class="card-body">
            <div class="d-flex gap-2 align-center flex-wrap">
                <div class="search-box" style="flex:1;min-width:220px">
                    <input type="text" class="form-input" placeholder="Buscar correo, nombre, asunto o contenido..."
                        value="${escapeHtml(st.search || '')}"
                        onkeydown="if(event.key==='Enter')applyEmailRepliesSearch(this.value)" id="email-replies-search">
                </div>
                <label class="d-flex align-center gap-1" style="white-space:nowrap">
                    <input type="checkbox" ${st.unreadOnly ? 'checked' : ''} onchange="toggleEmailRepliesUnread(this.checked)"> Solo sin leer
                </label>
                <button class="btn btn-primary btn-sm" onclick="applyEmailRepliesSearch(document.getElementById('email-replies-search').value)">Buscar</button>
                <button class="btn btn-secondary btn-sm" onclick="clearEmailRepliesFilters()">Limpiar</button>
            </div>
        </div>
    </div>
    <div class="card">
        <div class="table-wrap">
            <table>
                <thead><tr>
                    <th style="width:36px"></th><th>NOMBRE</th><th>CORREO</th><th>ASUNTO</th><th>FECHA</th><th style="width:40px"></th>
                </tr></thead>
                <tbody>${rowHtml || `<tr><td colspan="6" class="empty-state">No hay respuestas</td></tr>`}</tbody>
            </table>
        </div>
        <div class="pagination-container">${renderPagination(data, 'emailReplies')}</div>
    </div>`;
}

async function loadReplyContactPanel(replyId) {
    var el = document.getElementById('reply-contact-panel-' + replyId);
    if (!el) return;
    el.innerHTML = '<div class="text-muted text-sm">Cargando contacto...</div>';
    try {
        var data = await api('/api/email/replies/' + replyId + '/panel-contact');
        var c = data.contact;
        if (!c) {
            el.innerHTML = '<div class="reply-contact-panel"><div class="reply-contact-none text-muted">Sin contacto asociado</div>' +
                '<button class="btn btn-secondary btn-sm" onclick="dialZoiper(\'' + '' + '\',\'\')" style="display:none"></button></div>';
            return;
        }
        el.innerHTML = renderInlineContactPanel(c, replyId);
    } catch (e) {
        el.innerHTML = '<div class="reply-contact-panel"><div class="text-danger">Error al cargar contacto</div></div>';
    }
}

function renderInlineContactPanel(c, replyId) {
    var remarkBadgeMap = {
        'No contactable': 'badge-red', 'Promesa de pago': 'badge-green',
        'Dispuesto a pagar sin fondos': 'badge-yellow', 'No dispuesto a pagar': 'badge-orange'
    };
    var remarkBadge = c.remark ? '<span class="badge ' + (remarkBadgeMap[c.remark] || 'badge-blue') + '">' + escapeHtml(c.remark) + '</span>' : '<span class="text-secondary text-sm">-</span>';
    var amountVal = Number(c.amount || 0), discountVal = Number(c.discount_amount || 0);
    var amountCell = (amountVal || discountVal)
        ? '<div>$' + amountVal.toFixed(2) + '</div>' + (discountVal ? '<div style="font-size:12px;color:#10B981;">-$' + discountVal.toFixed(2) + '</div>' : '')
        : '<span class="text-secondary text-sm">-</span>';
    var phone = String(c.phone || '');
    var waHref = phone ? 'https://wa.me/' + phone.replace(/[^0-9]/g, '') : '';
    var linkCell = c.payment_link
        ? '<a href="' + escapeHtml(normalizePaymentLink(c.payment_link)) + '" target="_blank" rel="noopener" class="btn btn-ghost btn-sm" title="' + escapeHtml(c.payment_link) + '">Link de pago</a>'
        : '<span class="text-secondary text-sm">-</span>';
    return '<div class="reply-contact-panel">' +
        '<div class="reply-contact-head">' +
          '<div class="reply-contact-title">' + escapeHtml(c.name || 'Contacto') + '</div>' +
          (c.app_name ? '<span class="badge">' + escapeHtml(c.app_name) + '</span>' : '') +
        '</div>' +
        '<div class="reply-contact-grid">' +
          '<div class="rc-field"><span class="rc-label">Telefono</span><span>' + escapeHtml(phone || '-') + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Correo</span><span>' + escapeHtml(c.email || '-') + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">APP</span><span>' + escapeHtml(c.app_name || '-') + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Grupo</span><span>' + (c.group_name ? escapeHtml(c.group_name) : '-') + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Nota</span><span>' + remarkBadge + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Monto</span><span>' + amountCell + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">SMS</span><span>' + Number(c.sms_count || 0) + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Llamadas</span><span>' + Number(c.call_count || 0) + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Tiempo</span><span>' + formatDuration(Number(c.talk_time || 0)) + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Correos</span><span>' + Number(c.email_count || 0) + '</span></div>' +
          '<div class="rc-field"><span class="rc-label">Observaciones</span><span>' + escapeHtml(c.notes || '-') + '</span></div>' +
        '</div>' +
        '<div class="reply-contact-actions">' +
          (phone ? '<a class="btn btn-secondary btn-sm" href="tel:' + escapeHtml(phone) + '">Llamar</a>' : '') +
          (phone ? '<button class="btn btn-secondary btn-sm" onclick="dialZoiper(\'' + escapeHtml(phone.replace(/'/g, '')) + '\',\'' + escapeHtml(String(c.name || '').replace(/'/g, '')) + '\')">Zoiper</button>' : '') +
          (waHref ? '<a class="btn btn-secondary btn-sm" target="_blank" rel="noopener" href="' + waHref + '">WhatsApp</a>' : '') +
          '<button class="btn btn-primary btn-sm" onclick="showEditContactModal(' + c.id + ', function(){ ' + (replyId === 'dial' ? 'if(window._dialCardReload) window._dialCardReload();' : 'loadReplyContactPanel(' + replyId + ');') + ' })">Editar</button>' +
          '<button class="btn btn-danger btn-sm" onclick="deleteContact(' + c.id + ', function(){ ' + (replyId === 'dial' ? 'if(window._dialCardReload) window._dialCardReload();' : 'loadReplyContactPanel(' + replyId + ');') + ' })">Eliminar</button>' +
        '</div>' +
      '</div>';
}

async function toggleReply(id) {
    var st = state.emailReplies;
    if (st.expanded.has(id)) { st.expanded.delete(id); renderEmailReplies(document.getElementById('page-content')); return; }
    st.expanded.add(id);
    renderEmailReplies(document.getElementById('page-content'));
    loadReplyContactPanel(id);
    var r = (state.emailRepliesData.replies || []).find(function(x) { return x.id === id; });
    if (r && !r.is_read) {
        try {
            await api('/api/email/replies/' + id + '/read', { method: 'POST', body: { read: true } });
            r.is_read = 1;
            state.emailRepliesData.unread = Math.max(0, (state.emailRepliesData.unread || 1) - 1);
            renderEmailReplies(document.getElementById('page-content'));
        } catch (e) { /* non fatal */ }
    }
}

function applyEmailRepliesSearch(v) { state.emailReplies.search = (v || '').trim(); state.emailReplies.page = 1; loadEmailReplies(); }
function toggleEmailRepliesUnread(v) { state.emailReplies.unreadOnly = v; state.emailReplies.page = 1; loadEmailReplies(); }
function clearEmailRepliesFilters() {
    state.emailReplies.search = ''; state.emailReplies.unreadOnly = false; state.emailReplies.page = 1;
    loadEmailReplies();
}

// ---- Admin SMTP config ----
function emailFrequencyForm(limits) {
    if (!limits) return '<div class="alert alert-error">No se pudo cargar la frecuencia de envío. Vuelve a cargar la página.</div>';
    return '<div class="card mb-4"><div class="card-header"><h2 style="margin:0;">Frecuencia por dirección de correo</h2></div>' +
        '<form class="card-body" onsubmit="saveEmailFrequency(event)">' +
        '<p class="text-secondary text-sm mb-3">Cada dirección tiene su propio límite, compartido por todos los equipos. Se cuentan las últimas 24 horas, sin reinicio a medianoche.</p>' +
        '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr));gap:12px">' +
        '<div class="form-group"><label for="em-freq-limit">Máximo en 24 horas</label><select id="em-freq-limit" name="max_per_24h">' +
        [1,2,3].map(n => '<option value="' + n + '"' + (limits.max_per_24h === n ? ' selected' : '') + '>' + n + (n === 1 ? ' correo' : ' correos') + '</option>').join('') +
        '</select></div><div class="form-group"><label for="em-freq-gap">Intervalo mínimo en horas (1 a 24)</label>' +
        '<input id="em-freq-gap" name="interval_hours" type="number" required min="1" max="24" step="1" value="' + Number(limits.interval_hours) + '"></div></div>' +
        '<p class="text-secondary text-sm mb-3">Se aplican ambas reglas. Los cambios también afectan a los envíos pendientes. Los correos bloqueados se omiten.</p>' +
        (limits.inbound_configured ?
            '<p class="text-secondary text-sm mb-3">Cada respuesta verificada permite una contestación individual adicional desde el mismo remitente durante 24 horas. No se reinicia el cupo ni se levantan los bloqueos.</p>' :
            '<p class="alert alert-warning">Para habilitar una contestación adicional por respuesta, configura el tema SNS de correo entrante (SES_INBOUND_TOPICS).</p>') +
        '<button type="submit" class="btn btn-primary">Guardar frecuencia</button> <span role="status"></span></form></div>';
}

async function saveEmailFrequency(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const status = form.querySelector('[role="status"]');
    const button = form.querySelector('button');
    const body = {
        max_per_24h: Number(form.elements.max_per_24h.value),
        interval_hours: Number(form.elements.interval_hours.value)
    };
    button.disabled = true;
    status.textContent = 'Guardando…';
    try {
        await api('/api/config/email/frequency', {method: 'PUT', body});
        status.textContent = 'Frecuencia guardada.';
    } catch (err) {
        status.textContent = err.message;
    } finally {
        button.disabled = false;
    }
}

async function renderEmailConfig(container) {
    container.innerHTML = loadingHtml();
    try {
        var results = await Promise.all([
            api('/api/config/email/providers'),
            api('/api/config/email'),
            api('/api/config/email/senders').catch(function() { return { senders: [] }; }),
            api('/api/email/fixed-template').catch(function() { return { exists: false, enabled: false, subject: '', body: '', updated_by: '' }; }),
            api('/api/config/email/frequency').catch(() => null)
        ]);
        var prov = results[0], cfg = results[1] || {}, sendersData = results[2] || {}, ft = results[3] || {};
        window._emailProviders = prov.providers || [];
        cfg = cfg || {};
        window._emailFixedTemplate = ft;
        var appTestOpts = ((sendersData.senders || []).filter(function(s) { return s.is_active !== false; })).map(function(s) {
            return '<option value="' + escapeHtml(s.app_name) + '">' + escapeHtml(s.app_name) + ' (' + escapeHtml(s.from_email) + ')</option>';
        }).join('');
        var provOpts = window._emailProviders.map(function(p) {
            return '<option value="' + p.key + '"' + (cfg.provider === p.key ? ' selected' : '') + '>' + escapeHtml(p.label) + '</option>';
        }).join('');
        var pwdPlaceholder = cfg.has_password ? '•••••••• (dejar vacio para conservar)' : 'Contrasena o clave SMTP';
        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Configuracion de Correo (SMTP)</h1>' +
            '<div class="card mb-4"><div class="card-body">' +
              '<div class="' + (cfg.configured ? 'alert alert-success' : 'alert alert-warning') + '" style="margin-bottom:16px;">' +
                (cfg.is_active === false ? 'Pausado. Al reactivar SMTP se reanudan los envíos pendientes.' : cfg.configured ? 'Activo. Los correos se envían realmente.' : 'Sin configurar. Los envíos quedan en modo simulación.') +
              '</div>' +
              '<form onsubmit="handleSaveEmailConfig(event)">' +
                '<div class="form-group"><label>Proveedor</label><select id="em-provider" onchange="applyEmailProviderPreset(this.value)">' + provOpts + '</select><small class="text-secondary">Elegir un proveedor autocompleta servidor y puerto; puedes ajustarlos despues.</small></div>' +
                '<div class="form-row" style="display:grid;grid-template-columns:2fr 1fr 1fr;gap:12px;">' +
                  '<div class="form-group"><label>Servidor SMTP (host)</label><input id="em-host" type="text" value="' + escapeHtml(cfg.host || '') + '" placeholder="smtp.ejemplo.com"></div>' +
                  '<div class="form-group"><label>Puerto</label><input id="em-port" type="number" value="' + (cfg.port != null ? cfg.port : 587) + '"></div>' +
                  '<div class="form-group"><label>Seguridad</label><select id="em-security"><option value="tls"' + ((cfg.use_tls && !cfg.use_ssl) ? ' selected' : '') + '>STARTTLS (587)</option><option value="ssl"' + (cfg.use_ssl ? ' selected' : '') + '>SSL (465)</option><option value="none"' + ((!cfg.use_tls && !cfg.use_ssl) ? ' selected' : '') + '>Ninguno (25)</option></select></div>' +
                '</div>' +
                '<div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">' +
                  '<div class="form-group"><label>Usuario SMTP</label><input id="em-username" type="text" value="' + escapeHtml(cfg.username || '') + '" placeholder="usuario@tuempresa.com"></div>' +
                  '<div class="form-group"><label>Contrasena SMTP</label><input id="em-password" type="password" autocomplete="new-password" placeholder="' + pwdPlaceholder + '"></div>' +
                '</div>' +
                '<div class="form-row" style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">' +
                  '<div class="form-group"><label>Correo remitente (From)</label><input id="em-from" type="email" value="' + escapeHtml(cfg.from_email || '') + '" placeholder="usuario@tuempresa.com"></div>' +
                  '<div class="form-group"><label>Nombre remitente</label><input id="em-fromname" type="text" value="' + escapeHtml(cfg.from_name || '') + '" placeholder="Mi Empresa"></div>' +
                '</div>' +
                '<div class="form-group"><label class="text-secondary text-sm" style="display:flex;align-items:center;gap:8px;font-weight:400;"><input type="checkbox" id="em-active"' + (cfg.is_active === false ? '' : ' checked') + '> Configuracion activa</label></div>' +
                '<div class="form-group"><label>Correo para la prueba</label><input id="em-test-to" type="email" placeholder="business@rileciones.com" value=""><small class="text-secondary">En modo sandbox de SES, usa una direccion verificada. Si se deja vacio, se envia al correo remitente.</small></div>' +
                '<div class="form-group"><label>APP del remitente para la prueba (opcional)</label><select id="em-test-app"><option value="">-- Remitente global por defecto --</option>' + appTestOpts + '</select><small class="text-secondary">Al elegir una APP, la prueba sale con la direccion configurada para esa APP, exactamente igual que un envio real. Sirve para verificar las direcciones por APP.</small></div>' +
                '<div id="em-msg"></div>' +
                '<div style="display:flex;gap:8px;flex-wrap:wrap;"><button type="submit" class="btn btn-primary">Guardar configuracion</button><button type="button" class="btn btn-secondary" onclick="handleTestEmailConfig()" ' + (cfg.is_active === false ? 'disabled' : '') + '>Enviar correo de prueba</button></div>' +
              '</form>' +
            '</div></div>' +
            emailFrequencyForm(results[4]) +
            '<div class="card"><div class="card-body"><h3 style="margin-bottom:8px;">Proveedores soportados</h3><p class="text-secondary text-sm" style="margin-bottom:8px;">Microsoft 365 / Google Workspace usan autenticacion de aplicacion: en Google activa la verificacion en 2 pasos y crea una "contrasena de aplicacion"; en Microsoft usa una cuenta con SMTP AUTH habilitado. Amazon SES, Mailgun y SendGrid generan credenciales SMTP dedicadas en su consola.</p></div></div>' +
            '<div class="card mb-4"><div class="card-header"><h2 style="margin:0;">Plantilla fija (obligatoria)</h2></div><div class="card-body">' +
              '<p class="text-secondary text-sm" style="margin-bottom:10px;">Al activarla, <strong>ningun usuario podra redactar correos libres</strong>: el servidor fuerza este asunto y mensaje en todos los envios (asi se evitan textos de cobro agresivos que disparan quejas y el reinicio de la probation de SES). Las variables de contacto (por ej. {nombre}, {payment_link}) se siguen completando por destinatario.</p>' +
              '<div id="ft-msg"></div>' +
              '<div class="form-group"><label>Asunto fijo</label><input type="text" id="ft-subject" maxlength="500" value="' + escapeHtml(ft.subject || '') + '" placeholder="Ej: Estado de su cuenta"></div>' +
              '<div class="form-group"><label>Mensaje fijo</label><textarea id="ft-body" rows="7" placeholder="Estimado {nombre}, en {app_name} tenemos un saldo pendiente de {amount}. Si ya realizo el pago, ignore este correo. Cualquier duda, responda a este mensaje. Saludos cordiales.">' + escapeHtml(ft.body || '') + '</textarea><div class="var-chips">' + variableChips('ft-body') + '</div><small class="text-secondary">Variables disponibles: {nombre}, {telefono}, {app_name}, {amount}, {discount}, {payment_link}. Respete las llaves tal cual.</small></div>' +
              '<div class="form-group"><label class="text-secondary text-sm" style="display:flex;align-items:center;gap:8px;font-weight:400;"><input type="checkbox" id="ft-enabled"' + (ft.enabled ? ' checked' : '') + '> Activar plantilla fija (bloquea la edicion libre del mensaje)</label></div>' +
              '<div style="display:flex;gap:8px;flex-wrap:wrap;"><button class="btn btn-primary" onclick="handleSaveFixedTemplate()">Guardar plantilla fija</button></div>' +
              (ft.updated_by ? '<p class="text-secondary text-sm" style="margin-top:8px;">Ultima actualizacion por ' + escapeHtml(ft.updated_by) + '.</p>' : '') +
            '</div></div>' +
            '<div class="card mb-4"><div class="card-body flex-between"><div><h3 style="margin-bottom:4px;">Direcciones de envio por APP</h3><p class="text-secondary text-sm">Cada APP puede enviar desde su propio correo remitente. Se gestiona en su propia pagina.</p></div><a href="#/email-senders" class="btn btn-primary btn-sm" onclick="navigateTo(\'email-senders\');return false;">Gestionar direcciones por APP</a></div></div>';
    } catch (e) {
        container.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    }
}

var SMS_PRICING_COUNTRIES = [
    { code: 'MX', name: 'Mexico' },
    { code: 'CO', name: 'Colombia' },
    { code: 'PE', name: 'Peru' },
    { code: 'AR', name: 'Argentina' },
    { code: 'CL', name: 'Chile' }
];

async function renderEmailPricing(container) {
    container.innerHTML = loadingHtml();
    var smsPricingLoadError = '';
    try {
        var [pData, smsPricingData] = await Promise.all([
            api('/api/config/email/pricing'),
            api('/api/config/sms/pricing').catch(function(e) {
                smsPricingLoadError = e && e.message ? e.message : 'Error cargando precios SMS';
                return { configs: [], error: smsPricingLoadError };
            })
        ]);
        var emailUnit = (pData.unit_price != null ? pData.unit_price : 0);
        var smsConfigs = smsPricingData.configs || [];
        var existingCountries = {};
        smsConfigs.forEach(function(c) { existingCountries[(c.country || '').toUpperCase()] = true; });
        // Dropdown options: only countries not already added
        var opts = SMS_PRICING_COUNTRIES.filter(function(c) { return !existingCountries[c.code]; });
        var ddOptions = opts.length
            ? opts.map(function(c) { return '<option value="' + c.code + '">' + escapeHtml(c.name) + '</option>'; }).join('')
            : '<option value="">No hay paises disponibles</option>';
        var smsRows = smsConfigs.length ? smsConfigs.map(function(c) {
            return '<tr>' +
                '<td><strong>' + escapeHtml(c.country_name || c.country) + ' (' + escapeHtml(c.country) + ')</strong></td>' +
                '<td style="white-space:nowrap;"><input type="number" step="any" min="0" id="sp-sms-' + c.id + '" value="' + (c.unit_price != null ? c.unit_price : 0) + '" style="max-width:160px;"></td>' +
                '<td class="text-right" style="white-space:nowrap;">' +
                  '<button class="btn btn-primary btn-sm" onclick="saveSmsCountryPricing(' + c.id + ')">Guardar</button> ' +
                  '<button class="btn btn-danger btn-sm" onclick="deleteSmsPricing(' + c.id + ')">Eliminar</button>' +
                '</td></tr>';
        }).join('') : '<tr><td colspan="3" class="text-center text-secondary" style="padding:18px;">Agregue un pais para fijar su precio por SMS.</td></tr>';
        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Facturacion (SMS y Correo)</h1>' +
            '<div class="card mb-4"><div class="card-header"><h2 style="margin:0;">Correo (facturacion global)</h2></div><div class="card-body">' +
                '<p class="text-secondary" style="margin-bottom:14px;">El precio se guarda al enviar cada correo real. Los cambios solo afectan a envíos futuros, incluidos los pendientes. Para los correos anteriores sin precio individual se conserva la tarifa de referencia de USD ' + Number(pData.legacy_unit_price ?? 0).toFixed(6) + ' por correo.</p>' +
                '<div class="form-row" style="display:grid;grid-template-columns:1fr auto auto;gap:12px;align-items:end;">' +
                  '<div class="form-group"><label>Precio por correo</label><input id="ep-price" type="number" step="any" min="0" value="' + emailUnit + '" style="max-width:220px;"></div>' +
                  '<div><button class="btn btn-primary" onclick="saveEmailPricing()">Guardar</button></div>' +
                '</div>' +
                '<div id="ep-msg" style="margin-top:10px;"></div>' +
            '</div></div>' +
            '<div class="card mb-4"><div class="card-header"><h2 style="margin:0;">SMS (facturacion por pais)</h2></div><div class="card-body">' +
                '<p class="text-secondary" style="margin-bottom:14px;">El costo por SMS se factura por <strong>segmento</strong> y usa el <strong>precio configurado para cada pais</strong> (país del canal utilizado). Agregue el precio por país.</p>' +
                '<div class="form-row" style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;align-items:end;margin-bottom:16px;">' +
                  '<div class="form-group"><label>Pais</label><select id="sp-country" style="max-width:220px;">' + ddOptions + '</select></div>' +
                  '<div class="form-group"><label>Precio por SMS</label><input id="sp-new-price" type="number" step="any" min="0" value="0" style="max-width:220px;"></div>' +
                  '<div><button class="btn btn-success" onclick="addSmsPricing()">Agregar</button></div>' +
                '</div>' +
                '<div style="overflow-x:auto;margin-bottom:16px;"><table class="data-table"><thead><tr>' +
                  '<th>Pais</th><th>Precio por SMS</th><th class="text-right">Accion</th>' +
                '</tr></thead><tbody>' + smsRows + '</tbody></table></div>' +
                '<div id="sp-msg" style="margin-top:10px;"></div>' +
                (smsPricingLoadError ? '<div class="alert alert-error" style="margin-top:10px;">Error al cargar precios SMS: ' + escapeHtml(smsPricingLoadError) + '</div>' : '') +
            '</div></div>';
    } catch (e) {
        container.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    }
}

async function saveEmailPricing() {
    var msg = document.getElementById('ep-msg');
    if (msg) msg.innerHTML = '';
    var input = document.getElementById('ep-price');
    try {
        await api('/api/config/email/pricing', { method: 'POST', body: { unit_price: input.value } });
        if (msg) msg.innerHTML = '<div class="alert alert-success">Precio actualizado.</div>';
        renderEmailPricing(document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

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
        renderEmailPricing(document.getElementById('page-content'));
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
        renderEmailPricing(document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

async function deleteSmsPricing(configId) {
    var msg = document.getElementById('sp-msg');
    if (msg) msg.innerHTML = '';
    if (!panelConfirm('Seguro que desea eliminar el precio por SMS de este pais?')) return;
    try {
        await api('/api/config/sms/pricing/' + configId, { method: 'DELETE' });
        if (msg) msg.innerHTML = '<div class="alert alert-success">Precio por SMS eliminado.</div>';
        renderEmailPricing(document.getElementById('page-content'));
    } catch (e) { if (msg) msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(e.message) + '</div>'; }
}

function renderEmailSendersPage(container) {
    _configPageMode = 'email-senders';
    container.innerHTML = loadingHtml();
    api('/api/config/email/senders').then(function(data) {
        data = data || {};
        container.innerHTML =
            '<h1 class="mb-4" style="font-size:22px;font-weight:700;">Direcciones de envio por APP</h1>' +
            '<div class="alert alert-info mb-3"><div class="card-body" style="padding:12px;">Cada APP se configura con su propio correo remitente. Las APP sin una direccion asignada usan el remitente global del SMTP.</div></div>' +
            renderEmailSendersCard(data);
    }).catch(function(e) {
        container.innerHTML = '<div class="empty-state"><p>' + escapeHtml(e.message) + '</p></div>';
    });
}

function renderEmailSendersCard(data) {
    var senders = data.senders || [];
    var defaultFrom = data.default_from_email || '';
    // Every visible row is editable/deletable. For a team_admin, NULL-team rows
    // are the global system defaults (act as fallback); they stay editable so
    // each team can manage the APP->sender mappings it sees. A Sistema badge
    // simply marks the shared global rows for clarity.
    var rows = senders.length ? senders.map(function(s) {
        var badge = s.is_active === false
            ? '<span class="badge badge-secondary">Inactiva</span>'
            : '<span class="badge badge-success">Activa</span>';
        var isGlobal = !s.team_creator_id;
        var scopeTxt = isGlobal
            ? ' <span class="badge badge-info">Sistema</span>'
            : ' <span class="badge badge-info">' + escapeHtml(s.team_name || '#' + s.team_creator_id) + '</span>';
        var actions =
            '<button class="btn btn-secondary btn-sm" onclick="editEmailSender(' + s.id + ')">Editar</button> ' +
            '<button class="btn btn-danger btn-sm" onclick="deleteEmailSender(' + s.id + ')">Eliminar</button>';
        return '<tr>' +
            '<td><strong>' + escapeHtml(s.app_name) + '</strong>' + scopeTxt + '</td>' +
            '<td>' + escapeHtml(s.from_email) + (s.from_name ? ' <span class="text-secondary text-sm">(' + escapeHtml(s.from_name) + ')</span>' : '') + '</td>' +
            '<td>' + badge + '</td>' +
            '<td class="text-right" style="white-space:nowrap;">' + actions + '</td></tr>';
    }).join('') : '<tr><td colspan="4" class="text-center text-secondary" style="padding:20px;">Sin direcciones por APP</td></tr>';
    return '<div class="card mb-4"><div class="card-body">' +
        '<div class="flex-between" style="align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:4px;">' +
          '<h3 style="margin-bottom:4px;">Direcciones de envio por APP</h3>' +
          '<div style="display:flex;gap:8px;flex-wrap:wrap;">' +
            '<button type="button" class="btn btn-secondary btn-sm" onclick="downloadEmailSendersTemplate()">' +
              'Descargar plantilla</button>' +
            '<button type="button" class="btn btn-primary btn-sm" onclick="document.getElementById(\'es-bulk-file\').click()">' +
              'Carga masiva</button>' +
          '</div>' +
        '</div>' +
        '<input type="file" id="es-bulk-file" accept=".xlsx,.csv,.txt" style="display:none;" onchange="handleEmailSendersBulk(this)">' +
        '<div id="es-bulk-msg">' + emailSendersBulkResultHtml() + '</div>' +
        '<p class="text-secondary text-sm" style="margin-bottom:14px;">Los contactos de cada APP de su equipo se envian desde una direccion distinta. ' +
        'Las APP con etiqueta Sistema son los remitentes globales; las APP sin una direccion configurada usan el remitente global' +
        (defaultFrom ? ' (<strong>' + escapeHtml(defaultFrom) + '</strong>)' : '') + '. ' +
        'Use <strong>Carga masiva</strong> para importar varias APP desde un archivo .xlsx/.csv (columnas: APP, Correo remitente, Nombre remitente opcional, Activa); las APP existentes se actualizan.</p>' +
        '<div style="overflow-x:auto;margin-bottom:16px;"><table class="data-table"><thead><tr>' +
          '<th>APP</th><th>Correo remitente</th><th>Estado</th><th class="text-right">Acciones</th>' +
        '</tr></thead><tbody id="em-senders-rows">' + rows + '</tbody></table></div>' +
        '<div id="em-sender-form" style="border-top:1px solid var(--border-color,#E2E8F0);padding-top:16px;">' +
          '<div class="form-row" style="display:grid;grid-template-columns:1fr 1.4fr 1fr;gap:12px;">' +
            '<div class="form-group"><label>Nombre de la APP</label><input id="es-app" type="text" placeholder="Ej. App Prestamos MX"></div>' +
            '<div class="form-group"><label>Correo remitente</label><input id="es-email" type="email" placeholder="cobranza@app-dominio.com"></div>' +
            '<div class="form-group"><label>Nombre remitente (opcional)</label><input id="es-name" type="text" placeholder="Cobranza APP"></div>' +
          '</div>' +
          '<div class="form-group"><label class="text-secondary text-sm" style="display:flex;align-items:center;gap:8px;font-weight:400;"><input type="checkbox" id="es-active" checked> Activa</label></div>' +
          '<div id="es-msg"></div>' +
          '<div style="display:flex;gap:8px;">' +
            '<button type="button" class="btn btn-primary" id="es-save" onclick="saveEmailSender()">Agregar direccion</button>' +
            '<button type="button" class="btn btn-secondary" id="es-cancel" style="display:none;" onclick="resetEmailSenderForm()">Cancelar</button>' +
          '</div>' +
        '</div>' +
    '</div></div>';
}

function emailSenderFormPayload() {
    return {
        app_name: document.getElementById('es-app').value.trim(),
        from_email: document.getElementById('es-email').value.trim(),
        from_name: document.getElementById('es-name').value.trim(),
        is_active: document.getElementById('es-active').checked
    };
}

function resetEmailSenderForm() {
    state.editingEmailSenderId = null;
    document.getElementById('es-app').value = '';
    document.getElementById('es-email').value = '';
    document.getElementById('es-name').value = '';
    document.getElementById('es-active').checked = true;
    document.getElementById('es-save').textContent = 'Agregar direccion';
    document.getElementById('es-cancel').style.display = 'none';
    var m = document.getElementById('es-msg');
    if (m) m.innerHTML = '';
}

async function saveEmailSender() {
    var msg = document.getElementById('es-msg');
    msg.innerHTML = '';
    var payload = emailSenderFormPayload();
    if (!payload.app_name) { msg.innerHTML = '<div class="alert alert-error">El nombre de la APP es requerido.</div>'; return; }
    if (!payload.from_email) { msg.innerHTML = '<div class="alert alert-error">El correo remitente es requerido.</div>'; return; }
    try {
        var id = state.editingEmailSenderId;
        if (id) {
            await api('/api/config/email/senders/' + id, { method: 'PUT', body: payload });
        } else {
            await api('/api/config/email/senders', { method: 'POST', body: payload });
        }
        showToast('Direccion guardada', 'success');
        refreshEmailConfigPage();
    } catch (err) { msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(err.message) + '</div>'; }
}

async function editEmailSender(id) {
    try {
        var data = await api('/api/config/email/senders');
        var s = (data.senders || []).find(function(x) { return x.id === id; });
        if (!s) return;
        state.editingEmailSenderId = id;
        document.getElementById('es-app').value = s.app_name || '';
        document.getElementById('es-email').value = s.from_email || '';
        document.getElementById('es-name').value = s.from_name || '';
        document.getElementById('es-active').checked = s.is_active !== false;
        document.getElementById('es-save').textContent = 'Guardar cambios';
        document.getElementById('es-cancel').style.display = '';
        document.getElementById('em-sender-form').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) { showToast(err.message, 'error'); }
}

async function deleteEmailSender(id) {
    if (!panelConfirm('Eliminar esta direccion de envio por APP? Los contactos de esa APP volveran a usar el remitente global.')) return;
    try {
        await api('/api/config/email/senders/' + id, { method: 'DELETE' });
        refreshEmailConfigPage();
    } catch (err) { showToast(err.message, 'error'); }
}

function emailSendersBulkResultHtml() {
    var data = _emailSendersBulkResult;
    if (!data) return '';
    if (data.isError) {
        return '<div class="alert alert-error" style="margin:10px 0;">Error al cargar <strong>' +
            escapeHtml(data.file || 'archivo') + '</strong>: ' + escapeHtml(data.error || '') + '</div>';
    }
    var inv = data.invalid || [];
    var invHtml = inv.length
        ? '<details style="margin-top:8px;"><summary class="text-sm" style="cursor:pointer;">Ver ' + inv.length + ' fila(s) no importada(s)</summary>' +
          '<table class="data-table text-sm" style="margin-top:6px;"><thead><tr><th>Fila</th><th>APP</th><th>Motivo</th></tr></thead><tbody>' +
          inv.map(function(x) {
              return '<tr><td>' + escapeHtml(String(x.row)) + '</td><td>' + escapeHtml(x.app || '') + '</td><td>' + escapeHtml(x.error || '') + '</td></tr>';
          }).join('') + '</tbody></table></details>'
        : '';
    var cls = inv.length ? 'alert-warning' : 'alert-success';
    return '<div class="alert ' + cls + '" style="margin:10px 0;">' +
        'Carga de <strong>' + escapeHtml(data.file || 'archivo') + '</strong>: ' +
        (data.added_count || 0) + ' agregada(s), ' +
        (data.updated_count || 0) + ' actualizada(s), ' +
        (data.invalid_count || 0) + ' no importada(s).' + invHtml + '</div>';
}

function downloadEmailSendersTemplate() {
    // Authenticated file download: fetch as blob (cookie auth) instead of a raw link.
    fetch('/api/config/email/senders/template', { credentials: 'same-origin' })
        .then(function(res) {
            if (!res.ok) throw new Error('No se pudo descargar la plantilla');
            return res.blob();
        })
        .then(function(blob) {
            var url = window.URL.createObjectURL(blob);
            var a = document.createElement('a');
            a.href = url; a.download = 'plantilla_remitentes_app.xlsx';
            document.body.appendChild(a); a.click(); a.remove();
            window.URL.revokeObjectURL(url);
        })
        .catch(function(err) { showToast(err.message, 'error'); });
}

async function handleEmailSendersBulk(input) {
    var file = input.files && input.files[0];
    if (!file) return;
    var fd = new FormData();
    fd.append('file', file);
    var fileName = file.name;
    try {
        var resp = await fetch('/api/config/email/senders/bulk', {
            method: 'POST',
            body: fd,
            credentials: 'same-origin'
        });
        var data = null;
        try { data = await resp.json(); } catch (e) { data = null; }
        if (!resp.ok || (data && data.error && !(data.added_count || data.updated_count))) {
            throw new Error((data && data.error) || ('Error HTTP ' + resp.status));
        }
        if (data) { data.file = fileName; _emailSendersBulkResult = data; }
        showToast('Carga masiva completada', 'success');
        // Re-fetch the list; renderEmailSendersCard re-injects the persisted result.
        refreshEmailConfigPage();
    } catch (err) {
        _emailSendersBulkResult = { file: fileName, added_count: 0, updated_count: 0, invalid_count: 0, invalid: [], error: err.message, isError: true };
        showToast(err.message, 'error');
        refreshEmailConfigPage();
    } finally {
        input.value = '';
    }
}

function applyEmailProviderPreset(key) {
    var p = (window._emailProviders || []).find(function(x) { return x.key === key; });
    if (!p) return;
    var host = document.getElementById('em-host'), port = document.getElementById('em-port'), sec = document.getElementById('em-security');
    if (host && p.host && !host.value) host.value = p.host;
    else if (host && p.host) host.value = p.host;
    if (port) port.value = p.port;
    if (sec) sec.value = p.use_ssl ? 'ssl' : (p.use_tls ? 'tls' : 'none');
}

function emailConfigPayload() {
    var sec = document.getElementById('em-security').value;
    return {
        provider: document.getElementById('em-provider').value,
        host: document.getElementById('em-host').value.trim(),
        port: parseInt(document.getElementById('em-port').value || '587', 10),
        use_ssl: sec === 'ssl',
        use_tls: sec === 'tls',
        username: document.getElementById('em-username').value.trim(),
        password: document.getElementById('em-password').value,
        from_email: document.getElementById('em-from').value.trim(),
        from_name: document.getElementById('em-fromname').value.trim(),
        is_active: document.getElementById('em-active').checked
    };
}

async function handleSaveEmailConfig(e) {
    e.preventDefault();
    var msg = document.getElementById('em-msg');
    msg.innerHTML = '';
    try {
        await api('/api/config/email', { method: 'POST', body: emailConfigPayload() });
        msg.innerHTML = '<div class="alert alert-success">Configuracion guardada.</div>';
        refreshEmailConfigPage();
    } catch (err) { msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(err.message) + '</div>'; }
}

async function handleTestEmailConfig() {
    var msg = document.getElementById('em-msg');
    msg.innerHTML = '<div class="alert alert-info">Enviando prueba...</div>';
    try {
        var testToEl = document.getElementById('em-test-to');
        var testTo = testToEl ? testToEl.value.trim() : '';
        var testAppEl = document.getElementById('em-test-app');
        var testApp = testAppEl ? testAppEl.value.trim() : '';
        var res = await api('/api/config/email/test', {
            method: 'POST',
            body: { to: testTo || document.getElementById('em-from').value.trim(), app_name: testApp }
        });
        msg.innerHTML = '<div class="alert alert-success">' + escapeHtml(res.message || 'Prueba enviada') + '</div>';
    } catch (err) { msg.innerHTML = '<div class="alert alert-error">' + escapeHtml(err.message) + '</div>'; }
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
