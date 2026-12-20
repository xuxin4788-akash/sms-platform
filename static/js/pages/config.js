import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';
import { escapeHtml, formatDate } from '../core/format.js';

export function createPage({
        SMS_PRICING_COUNTRIES, VOICE_COUNTRY_LABELS, applyRoleSidebar, emailView,
        handleSessionExpiry, hideModal, loadPage, loadingHtml, menuRestriction, panelConfirm,
        renderAccessDenied, retentionLabel, roleMenuCatalog, showModal, showToast, invalidateRoles,
        setUnifiedMode
}) {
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
            invalidateRoles();
            hideModal(); showToast('Rol creado', 'success');
            if (state.currentPage === 'role-permissions') renderRolePermissions(document.getElementById('page-content'), role);
        } catch (err) { showToast('Error: ' + err.message, 'error'); }
    }

    async function deleteRole(role) {
        if (!panelConfirm('Esta seguro de eliminar el rol "' + role + '"?')) return;
        try {
            await api('/api/role-permissions/' + role, { method: 'DELETE' });
            invalidateRoles();
            showToast('Rol eliminado', 'success');
            if (state.currentPage === 'role-permissions') renderRolePermissions(document.getElementById('page-content'));
        } catch (err) { showToast(err.message, 'error'); }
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
        setUnifiedMode();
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
    // Retencion de contactos por categoria de empleado
    // ============================================================
    var retentionState = { categories: [], autoClear: null };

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

    return {
        renderTeamApiConfig, renderRolePermissions, renderUnifiedConfig, renderRetention,
        renderAiAssist, addSmsPricing, saveSmsCountryPricing, deleteSmsPricing,
        handlers: {
            addSmsPricing, aiClearResponse, aiCopyResponse, createRole, deleteCategory, deleteRole,
            deleteSmsPricing, handleAiSend, handleAiStop, runAutoClearNow, saveAutoClear, saveCategory,
            saveGlobalEmailLimit, saveSmsCountryPricing, saveTeamLimit, showCategoryModal
        }
    };
}
