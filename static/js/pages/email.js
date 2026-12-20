import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { escapeHtml, formatDate, todayLocalStr, withToday } from '../core/format.js';

export function createPage({
    loadingHtml, showToast, panelConfirm, refreshMyQuota, applyQuotaUI, quotaExceeded,
    normalizePaymentLink, variableChips, renderPagination, recordsPagination,
    loadRecordsFilters, validRecordsSelection, recordsExportButton, changeReportDay,
    formatDuration, refreshEmailConfigPage, renderAccessDenied, setSendersMode,
    SMS_PRICING_COUNTRIES
}) {
    state.emailSend = { mode: 'contacts', contactList: [], filtered: [], selected: new Set(), search: '' };
    state.emailRecords = withToday({ page: 1, search: '', status: '', team: '', sender: '' });
    state.emailReplies = { page: 1, search: '', unreadOnly: false, expanded: new Set() };
    var _emailSendersBulkResult = null; // last bulk-import result, re-injected after re-render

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

    function renderEmailSendersPage(container) {
        setSendersMode();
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

    function openInbox(container) {
        renderEmailReplies(container);
        return loadEmailReplies();
    }

    return {
        renderEmailSend, renderEmailRecords, openInbox, renderEmailConfig,
        renderEmailSendersPage, renderEmailPricing, loadEmailRecords, loadEmailReplies,
        handlers: {
            toggleEmailFixedTemplateMode, refreshEmailQuotaUI, refreshEmailSenderPreview,
            switchEmailMode, filterEmailContactList, toggleEmailContact, toggleAllEmailContacts,
            handleSendEmail, handleEmailRecordTeam, handleEmailRecordSender,
            handleEmailRecordDateFrom, handleEmailRecordDateTo, handleEmailRecordStatus,
            setEmailRecordsToday, clearEmailRecordFilters, triggerEmailRecordSearch,
            toggleReply, toggleEmailRepliesUnread, applyEmailRepliesSearch, clearEmailRepliesFilters,
            loadReplyContactPanel, saveEmailFrequency, handleSaveEmailConfig, handleSaveFixedTemplate,
            applyEmailProviderPreset, handleTestEmailConfig, saveEmailPricing,
            saveEmailSender, resetEmailSenderForm, editEmailSender, deleteEmailSender,
            downloadEmailSendersTemplate, handleEmailSendersBulk
        }
    };
}
