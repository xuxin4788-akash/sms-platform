import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { escapeHtml, formatDate, todayLocalStr } from '../core/format.js';
import { smsText } from '../core/i18n.js';

export function createPage({
    trackBackdrop, applyQuotaUI, hideModal, loadingHtml, panelConfirm, refreshConfigPage, refreshMyQuota, showModal,
    showToast, variableChips, WorkWatch
}) {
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
                    '<button class="embed-close" onclick="window.MobileNative?.closePanel?.()" aria-label="Cerrar">×</button>' +
                '</div>' +
                '<form class="embed-form" onsubmit="embedLogin(event)">' +
                    '<label>' + smsText('Usuario','用户名') + '<input id="embed-user" type="text" autocomplete="username" required></label>' +
                    '<label>' + smsText('Contraseña','密码') + '<input id="embed-pass" type="password" autocomplete="current-password" required></label>' +
                    '<button class="btn btn-primary w-full" type="submit">' + smsText('Entrar','登录') + '</button>' +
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
            if (location.hash === '#/quick-contact-embed') return location.reload();
            var d = await api('/api/auth/me');
            state.user = d.user;
            renderQuickSendEmbed();
        } catch (e) {
            err.textContent = e.message || 'Error al iniciar sesión';
        }
    }

    function renderQuickSendEmbed() {
        if (state.user.role === 'hr_recruiter') return window.location.replace('/panel#/staff-onboarding');
        if (WorkWatch.required(state.user)) return;
        if (['data_agent','trainer'].includes(state.user.role)) {
            window.location.replace('/panel');
            return;
        }
        document.body.className = 'embed-body';
        document.body.innerHTML =
            '<div class="embed-shell">' +
                '<div class="embed-head">' +
                    '<div class="embed-title">Envío rápido</div>' +
                    '<button class="embed-close" onclick="window.MobileNative?.closePanel?.()" aria-label="Cerrar">×</button>' +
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

    // ============================================================
    // In-app quick SMS sheet (FAB #quick-sms-fab)
    // ============================================================
    let qsRecipients = [];
    let qsContacts = [];

    const quickOverlay = document.getElementById('quick-sms-overlay');
    const quickBackdrop = quickOverlay && trackBackdrop(quickOverlay, closeQuickSms);

    function openQuickSms(prefillPhone) {
        if (!quickOverlay) return;
        quickBackdrop.reset();
        qsRecipients = [];
        qsIds.clear();
        qsContacts = [];
        if (prefillPhone) qsRecipients.push(prefillPhone);
        quickOverlay.style.display = 'flex';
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
        if (!quickOverlay || (ev && !quickBackdrop.consume(ev))) return;
        quickBackdrop.reset();
        quickOverlay.style.display = 'none';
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

    async function addSmsConfigForCountry(country, countryLabel) {
        if (!panelConfirm('Crear la configuracion SMS para ' + countryLabel + ' (' + country + ')?')) return;
        try {
            await api('/api/config/sms', { method: 'POST', body: { name: countryLabel, country: country.trim().toUpperCase(), domain: '', spid: '', api_pwd: '', sender_name: '', unit_price: 0 } });
            showToast('Configuracion SMS creada', 'success');
            refreshConfigPage();
        } catch (err) { showToast(err.message, 'error'); }
    }


    // The module is loaded after DOMContentLoaded. Wire the sheet once per page instance.
    const phone = document.getElementById('quick-sms-phone');
    if (phone) {
        phone.addEventListener('input', onQsPhoneInput);
        phone.addEventListener('keydown', onQsPhoneKey);
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape') closeQuickSms();
        });
    }

    return {
        renderSendSMS, renderTemplates, renderConfig, renderEmbedLogin, renderQuickSendEmbed,
        mountSmsAudit, _smsConfigCardHtml, reviewSms, openQuickSms, showBatchImportModal,
        handlers: {
            addQsTypedPhone, addSmsConfigForCountry, closeQuickSms, commitPhoneInput, deleteApiConfig,
            deleteTemplate, embedLogin, handleAddTemplate, handleBatchImport, handleEditTemplate,
            handlePhoneInput, handleSaveApiConfig, handleSendSMS, handleTemplateSearch,
            loadGroupContacts, loadTemplateContent, onPhoneTyping, onQuickContentInput,
            onQuickPhoneInput, onQuickPhoneKey, onSendContentInput, openQuickSms, pickQsContactIndex,
            pickQuickContact, quickAddManual, removePhone, removeQsRecipient, removeQuickPhone,
            reviewSms, saveBillingPrice, schedulePhoneCommit, showAddApiConfig, showAddTemplateModal,
            showBatchImportModal, showEditTemplateModal, showSendPreviewModal, smsIssuesCsv,
            submitQuickSend, submitQuickSms, switchSendMode, testApiConfig, updateQuickSmsCount,
            updateSelectedContacts
        }
    };
}
