import { api } from '../core/api.js';
import { escapeHtml } from '../core/format.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';

export function createPage({
    loadingHtml, showModal, hideModal, showToast, panelConfirm,
    renderPagination, lastCallCell, formatDuration, formatShortDate, normalizePaymentLink,
    applyMobileTableLabels, toEsDateInput
}) {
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

    return { renderContacts, showEditContactModal, deleteContact, handlers: {
        handleContactSearch, handleContactGroupFilter, handleContactRemarkFilter,
        setContactFilter, resetContactFilters, showAddContactModal, handleAddContact,
        handleEditContact, showImportModal, importDeviceContacts, handleImport
    } };
}
