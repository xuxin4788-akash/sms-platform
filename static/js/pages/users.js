import { downloadBlob } from '../core/download.js';
import { api } from '../core/api.js';
import { escapeHtml, formatDate } from '../core/format.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';

import {downloadSheet,importDialog} from '../core/spreadsheet.js';

export function createPage({
    loadingHtml, showModal, hideModal, showToast, panelConfirm,
    ROLE_LABELS, ROLE_BADGE, StaffUI, retentionLabel, renderOperations
}) {
    let stageManagement=false;
    function stageCell(u){
        if(!stageManagement)return '';
        const title=[u.stage_client_code,u.stage_code].filter(Boolean).join(' · ')||'—';
        return u.role==='team_member'&&u.team_creator_id?
            `<td><button class="btn btn-ghost btn-sm" data-history="${u.id}" data-team="${u.team_creator_id}">${escapeHtml(title)}</button></td>`:'<td>—</td>';
    }
    async function stageTools(btn,root){
        const tools=document.createElement('span');
        tools.dataset.stageTools='';
        btn.before(tools);
        const admin=state.user.role==='admin';
        tools.innerHTML=(admin?'<select aria-label="Equipo" data-stage-team><option value="">Seleccione un equipo</option></select>':'')+
            '<button class="btn btn-secondary btn-sm" data-export>Exportar etapas</button> <button class="btn btn-secondary btn-sm" data-import>Importar etapas</button>';
        const select=tools.querySelector('select');
        const team=()=>admin?select.value:state.user.id;
        const url=op=>'/api/cases/account-stages/'+op+'?team_id='+team();
        const download=()=>downloadSheet(url('export'),'etapas_cuentas.xlsx');
        tools.querySelector('[data-export]').onclick=()=>download().catch(e=>showToast(e.message,'error'));
        tools.querySelector('[data-import]').onclick=()=>importDialog(root,{
            title:'Importar etapas',
            fields:`<button type="button" data-template>Exportar etapas</button>
                <p>Se reemplazará la etapa de cada cuenta incluida y se conservará el historial. Las demás cuentas no cambiarán.</p>
                <p>Una etapa vacía o SIN_ETAPA elimina la asignación actual. Máximo 2000 cuentas.</p>
                <label>Fecha de inicio (VE)<input type="date" name="effective_date"><small>En blanco para aplicar ahora</small></label>
                <label>Nota<input name="note" maxlength="500"></label>`,
            template:download,url:url('import'),
            summary:r=>smsText(`Actualizadas ${r.updated} · Eliminadas ${r.cleared} · Sin cambios ${r.unchanged}`,`覆盖 ${r.updated} · 清空 ${r.cleared} · 未变 ${r.unchanged}`),
            refresh:()=>renderUsers(root)
        });
        if(select){
            select.onchange=()=>tools.querySelectorAll('button').forEach(b=>b.hidden=!team());
            select.onchange();
            try{for(const t of await loadTeams(true))select.add(new Option(t.label,t.id));}
            catch(e){showToast(e.message,'error');}
        }
    }
    function stageBody(form,body){
        if(form.dataset.batch!==undefined && form.elements.team_creator_id?.value)
            body.team_id=form.elements.team_creator_id.value;
        const field=form.elements.stage_id;
        if(field && field.value!==field.dataset.initial)body.stage_id=field.value;
    }
    function stageFields(form,user={}){
        if(!stageManagement||!form)return;
        const holder=document.createElement('div');
        form.querySelector('[type=submit]').parentElement.before(holder);
        const parent=form.elements.team_creator_id,role=form.elements.role;
        let revision=0;
        async function load(){
            const id=++revision;
            holder.replaceChildren();
            const team=parent?parent.value:state.user.id;
            if(!team || (role?.tagName==='SELECT'&&role.value!=='team_member'))return;
            try{
                const {stages}=await api('/api/cases/stages?team_id='+team+'&include_inactive=false');
                if(id!==revision||!form.isConnected)return;
                const active=stages.filter(s=>s.client_active);
                const current=String(user.team_creator_id)===String(team)&&user.stage_id?user:null;
                holder.innerHTML='<div class="form-group"><label>Cliente</label><select name="stage_client_id"><option value="">—</option></select></div><div class="form-group"><label>Etapa</label><select name="stage_id"></select></div>';
                const client=form.elements.stage_client_id, stage=form.elements.stage_id;
                const clients=new Map(active.map(s=>[s.client_id,s.client_code+' · '+s.client_name]));
                if(current)clients.set(current.stage_client_id||'legacy',current.stage_client_code||'—');
                for(const [key,text] of clients)client.add(new Option(text,key));
                if(current)client.value=current.stage_client_id||'legacy';
                stage.dataset.initial=current?.stage_id||'';
                client.onchange=()=>{
                    stage.replaceChildren(new Option('Sin etapa',''));
                    for(const s of active.filter(s=>s.client_id===client.value))stage.add(new Option(s.code,s.id));
                };
                client.onchange();
                if(current){
                    if(!active.some(s=>s.id===current.stage_id))stage.add(new Option(current.stage_code,current.stage_id));
                    stage.value=current.stage_id;
                }
            }catch(e){showToast(e.message,'error');}
        }
        parent?.addEventListener('change',load);
        role?.addEventListener('change',load);
        load();
    }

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
    const staffRole = role => ['hr_recruiter','trainer'].includes(role);
    const staffOptions = '<option value="hr_recruiter">RR. HH.</option><option value="trainer">Capacitación</option>';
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
    async function equipoSelectHtml(selectedId, staff = false, currentLabel = '') {
        var teams = await loadTeams(true);
        if (staff) {
            // Only an existing assignment may survive a closed or inactive team.
            teams = teams.filter(t => t.staff_onboarding || t.id === selectedId);
            if (selectedId && !teams.some(t => t.id === selectedId)) {
                teams.push({id: selectedId, label: currentLabel || '#' + selectedId, staff_onboarding: false});
            }
        }
        var opts = '<option value="">Sin equipo</option>';
        opts += teams.map(function(t) {
            return '<option data-onboarding="' + Number(t.staff_onboarding) + '" value="' + t.id + '"' + (String(selectedId || '') === String(t.id) ? ' selected' : '') + '>' + escapeHtml(t.label) + '</option>';
        }).join('');
        return '<div class="form-group" id="equipo-field-group"><label>Equipo (Administrador de equipo)</label><select name="team_creator_id" id="user-equipo-select"' + (staff ? ' required' : '') + '>' + opts + '</select><small class="text-secondary">Asigna esta cuenta a un equipo. Comparte el alcance de datos de ese equipo.</small></div>';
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
            if(tbody && stageManagement!==!!data.stage_management) return renderUsers(container,true);
            stageManagement=!!data.stage_management;
            if (stageManagement) container.onclick=async e=>{
                const btn=e.target.closest('[data-history]');
                if (!btn) return;
                try{
                    const {history}=await api('/api/cases/account-stages/'+btn.dataset.history+'/history?team_id='+btn.dataset.team);
                    showModal('Historial de etapas','<div class="table-container"><table><thead><tr><th>Cliente</th><th>Etapa</th><th>Desde</th><th>Hasta</th><th>Nota</th></tr></thead><tbody>'+
                        history.map(h=>'<tr>'+[h.client_code,h.code,formatDate(h.started_at),h.ended_at?formatDate(h.ended_at):'—',h.note].map(v=>'<td>'+escapeHtml(v||'—')+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>');
                }catch(err){showToast(err.message,'error');}
            };
            if(!stageManagement)container.querySelector('[data-stage-tools]')?.remove();
            if(!stageManagement)container.onclick=null;
            const actions = viewer.userActions = data.actions || {};
            function applyActions() {
                const btn = container.querySelector('#refill-phones');
                if (StaffUI) {
                    if (!container.querySelector('[data-staff]')) btn.insertAdjacentHTML('beforebegin', StaffUI.button());
                    container.querySelector('[data-staff]').hidden = actions.manage === false;
                }
                window.trainingPoolEntry(btn);
                if(stageManagement&&!container.querySelector('[data-stage-tools]')) stageTools(btn,container);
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
                else if (myRole === 'team_admin') canEdit = (['team_member','data_agent'].includes(u.role) || (actions.staff_onboarding && staffRole(u.role))) && u.team_creator_id === state.user.id;
                const canViewPolicy = myRole === 'admin' || canEdit;
                canEdit = canEdit && actions.manage !== false;
                var checkbox = canEdit ? '<input type="checkbox" class="user-row-check" data-id="' + u.id + '" data-username="' + escapeHtml(u.username) + '" onchange="onBulkUserSelect()" style="width:16px;height:16px;accent-color:var(--primary);cursor:pointer;">' : '';
                var editBtn = canEdit ? '<button class="btn btn-ghost btn-sm btn-icon" onclick="showEditUserModal(' + u.id + ')" title="Editar"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path></svg></button>' : '';
                if(myRole==='admin' && !state.user.impersonation && u.role!=='admin' && u.is_active)
                    editBtn+='<button class="btn btn-secondary btn-sm" data-impersonate="'+Number(u.id)+'">Cambiar cuenta</button>';
                var roleBtn = u.role !== 'admin' && u.role !== 'hr_recruiter' && canViewPolicy &&
                    (u.role !== 'trainer' || myRole === 'admin' || (canEdit && actions.data !== false))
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
                const owner = u.bound_employee_training || u.in_training_pool
                    ? smsText('Capacitación','培训')
                    : u.bound_lead_name ? smsText('Líder: ','组长：') + u.bound_lead_name : '';
                const assignment = u.role === 'team_member' && [u.bound_employee_number, owner].filter(Boolean).join(' · ');
                return '<tr><td style="width:40px;">' + checkbox + '</td><td><strong>' + escapeHtml(u.username) + '</strong></td><td>' + escapeHtml(assignment || '-') + '</td><td><span class="badge ' + (ROLE_BADGE[u.role]||'badge-gray') + '">' + escapeHtml(u.group_lead ? smsText('Líder de grupo','组长') : u.role_label || ROLE_LABELS[u.role] || u.role) + '</span></td><td>' + teamCell + '</td>' + stageCell(u) + '<td>' + extCell + '</td><td>' + countryCell + '</td>' + ((myRole === 'admin' || myRole === 'team_admin') ? '<td>' + categoryCell + '</td>' : '') + '<td><span class="badge ' + (u.is_active ? 'badge-green' : 'badge-red') + '">' + (u.is_active ? 'Activo' : 'Desactivado') + '</span></td><td class="text-sm text-secondary">' + formatDate(u.created_at) + '</td><td style="white-space:nowrap;">' + editBtn + roleBtn + deleteBtn + '</td></tr>';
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
                roleOptions += staffOptions;
                roleOptions += customRolesOptionHTML(customRoles);
            } else {
                roleOptions += '<option value="team_member">Miembro de Equipo</option><option value="data_agent">Data Agent</option>';
            }

            if (myRole === 'team_admin' && actions.staff_onboarding) roleOptions += staffOptions;
            roleOptions += '<option value="group-lead">' + smsText('Líder de grupo','组长') + '</option>';
            var userCols = (myRole === 'admin' || myRole === 'team_admin') ? 11 : 10;
            container.innerHTML = '<div class="flex-between mb-4"><div><h1 style="font-size:22px;font-weight:700;">' + title + '</h1><p class="text-secondary" style="margin-top:4px;">' + desc + '</p></div><div style="display:flex;gap:8px;flex-wrap:wrap;">' + '<button class="btn btn-secondary btn-sm" onclick="showBulkCreateModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="12" y1="18" x2="12" y2="12"></line><line x1="9" y1="15" x2="15" y2="15"></line></svg> Creacion Masiva</button><button class="btn btn-secondary btn-sm" onclick="showBulkPasswordModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4"></path></svg> Clave Masiva</button><button class="btn btn-secondary btn-sm" id="users-export" onclick="exportUsers()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg> Exportar</button><button class="btn btn-secondary btn-sm" id="refill-phones"></button><button class="btn btn-danger btn-sm" id="bulk-delete-btn" onclick="bulkDeleteUsers()" disabled style="opacity:0.5;cursor:not-allowed;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"></polyline><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path></svg> Archivar (<span id="bulk-selected-count">0</span>)</button><button class="btn btn-primary btn-sm" onclick="showAddUserModal()"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"></line><line x1="5" y1="12" x2="19" y2="12"></line></svg> Nuevo</button></div></div><div id="bulk-action-bar" class="card mb-3" style="display:none;padding:10px 16px;background:var(--light-blue);border-color:var(--primary);"></div><div class="card mb-3"><div style="display:flex;gap:12px;align-items:center;padding:12px 16px;flex-wrap:wrap;"><div style="flex:1;min-width:200px;position:relative;"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="position:absolute;left:12px;top:50%;transform:translateY(-50%);color:var(--text-secondary);"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg><input type="text" id="user-search" class="form-control" placeholder="Buscar por usuario, número de empleado o líder..." value="' + escapeHtml(searchVal) + '" style="padding-left:36px;" oninput="debounceRenderUsers()"></div><select id="user-role-filter" class="form-control" style="width:auto;min-width:180px;" onchange="renderUsers(document.getElementById(\'page-content\'))">' + roleOptions + '</select></div></div><div class="card"><div class="table-container"><table><thead><tr><th style="width:40px;"><input type="checkbox" id="user-select-all" onchange="toggleAllUsers(this)" style="width:16px;height:16px;accent-color:var(--primary);cursor:pointer;"></th><th>Usuario</th><th>Empleado / Líder</th><th>Rol</th><th>Equipo</th>' + (stageManagement?'<th>Etapa</th>':'') + '<th>Extension</th><th>Pais</th>' + (userCols === 11 ? '<th>Categoria</th>' : '') + '<th>Estado</th><th>Creado</th><th>Acciones</th></tr></thead><tbody>' + (rows || '<tr><td colspan="' + userCols + '" class="empty-state">Sin usuarios</td></tr>') + '</tbody></table></div></div>';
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
            roleOptions += staffOptions;
            roleOptions += customRolesOptionHTML(customRoles);
        } else if (myRole === 'team_admin') {
            const actions = state.user.userActions || {};
            if (actions.create !== false) roleOptions += '<option value="team_member">Miembro de Equipo</option>';
            if (actions.create_data !== false) roleOptions += '<option value="data_agent">Data Agent</option>';
            if (actions.staff_onboarding && actions.manage && actions.create) roleOptions += staffOptions;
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
        stageFields(document.getElementById('add-user-role').form);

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
            ext.disabled = ['hr_recruiter','trainer'].includes(role.value) || role.selectedOptions[0]?.dataset.lead === '1' || role.value === 'data_agent' || role.value === 'team_member';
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
        if (teamSelect) {
            for (const option of teamSelect.options) {
                option.hidden = option.disabled = !!option.value && staffRole(role) && option.dataset.onboarding !== '1';
            }
            if (teamSelect.selectedOptions[0]?.disabled) teamSelect.value = '';
        }
        if (teamSelect) teamSelect.required = staffRole(role) || role === 'data_agent' || document.getElementById('add-user-role').selectedOptions[0]?.dataset.lead === '1';
        if (group) group.style.display = admin ? 'none' : '';
        const category = document.getElementById('add-user-role').form.elements.category_id;
        if (category) category.closest('.form-group').hidden = staffRole(role);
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
        stageBody(form,body);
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
        if (staffRole(u.role) || u.role === 'data_agent' || state.user.userActions?.voice === false ||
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
        var categoryHtml = staffRole(u.role) ? '' : await categoryFieldHtml(u.category_id);
        if (staffRole(u.role)) countryHtml = '';
        // Equipo assignment for system admin (member/custom-role accounts only).
        var editEquipoHtml = '';
        if (state.user.role === 'admin' && u.role !== 'team_admin' && u.role !== 'admin') {
            editEquipoHtml = await equipoSelectHtml(u.team_creator_id, staffRole(u.role), u.team_affiliation);
        }
        showModal('Editar Usuario', '<form onsubmit="handleEditUser(event, ' + id + ')"><div class="form-group"><label>Nombre de usuario</label><input type="text" value="' + escapeHtml(u.username) + '" disabled style="background:var(--bg);"></div><div class="form-group"><label>Rol</label><input type="text" value="' + escapeHtml(u.role_label||ROLE_LABELS[u.role]||u.role) + '" disabled style="background:var(--bg);"><small class="text-secondary">El rol no se puede cambiar despues de la creacion</small></div>' + editEquipoHtml + '<div class="form-group"><label>Nombre completo</label><input type="text" name="full_name" value="' + escapeHtml(u.full_name || '') + '"></div>' + countryHtml + categoryHtml + extHtml + '<div class="form-group"><label>Nueva contrasena (dejar vacio para no cambiar)</label><input type="password" name="password" minlength="6"></div><div class="form-group"><label>Estado</label><select name="is_active"><option value="1"' + (u.is_active?' selected':'') + '>Activo</option><option value="0"' + (!u.is_active?' selected':'') + '>Desactivado</option></select></div><div class="modal-footer" style="padding:16px 0 0;"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button><button type="submit" class="btn btn-primary">Actualizar</button></div></form>');
        if(u.role==='team_member')stageFields(document.querySelector('#modal-body form'),u);
    }

    async function handleEditUser(event, id) {
        event.preventDefault(); var form = event.target;
        try {
            var body = { full_name: form.full_name.value.trim(), is_active: parseInt(form.is_active.value) };
            if (form.country) body.country = form.country.value;
            if (form.password.value) body.password = form.password.value;
            if (form.assign_extension) body.assign_extension = !!form.assign_extension.checked;
            if (form.category_id) { body.category_id = form.category_id.value ? parseInt(form.category_id.value) : null; }
            var equipoSelect = form.querySelector('select[name="team_creator_id"]');
            if (equipoSelect) { body.team_creator_id = equipoSelect.value ? parseInt(equipoSelect.value) : null; }
            stageBody(form,body);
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
                '<div style="background:var(--light-blue);padding:10px 12px;border-radius:8px;font-size:13px;color:var(--text-secondary);margin-bottom:12px;">' + '<span id="bulk-target-hint">'+defaultPwdMsg+'</span> Maximo 500 usuarios por carga.</div>' +
                '<div id="bulk-result" style="display:none;margin-bottom:12px;"></div>' +
                '<div class="modal-footer" style="padding:16px 0 0;">' +
                    '<button type="button" class="btn btn-secondary" onclick="hideModal()">Cancelar</button>' +
                    '<button type="submit" class="btn btn-primary" id="bulk-create-submit">Crear Usuarios</button>' +
                '</div>' +
            '</form>'
        );
        const file = document.getElementById('bulk-import-file');
        if(myRole==='team_admin')stageFields(file.form);
        else if(stageManagement){
            const parent=document.createElement('select');
            parent.name='team_creator_id';
            parent.add(new Option(smsText('Crear administradores de equipo','创建团队管理员'),''));
            const label=document.createElement('label');
            label.textContent=smsText('Crear miembros en el equipo','在所选团队创建成员');
            label.append(parent);
            file.form.prepend(label);
            const link=file.form.querySelector('a[download]');
            const hint=document.getElementById('bulk-target-hint');
            parent.onchange=()=>{
                link.href='/api/users/template'+(parent.value?'?team_id='+parent.value:'');
                hint.textContent=parent.value?smsText('Se crearán miembros del equipo seleccionado.','将在所选团队创建成员。'):defaultPwdMsg;
            };
            stageFields(file.form);
            for(const team of await loadTeams(true))parent.add(new Option(team.label,team.id));
        }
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
        if (state.user.role === 'admin' && !form.elements.team_creator_id?.value && !defaultCountry) {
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
            stageBody(form,body);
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
        const stage={};
        stageBody(fileInput.form,stage);
        if(stage.team_id)formData.append('team_id',stage.team_id);
        if(stage.stage_id)formData.append('stage_id',stage.stage_id);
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
        if (state.user.role === 'admin' && !stage.team_id && (!importCountry || !importCountry.value)) {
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
            resultEl.textContent = err.message;
            if (err.rows?.length) {
                const list = document.createElement('ul');
                list.style.cssText = 'max-height:180px;overflow:auto';
                for (const row of err.rows) {
                    const item = document.createElement('li');
                    item.textContent = smsText('Fila ', '行 ') + (row.row ?? row.index + 2) + ' · ' + row.error;
                    list.append(item);
                }
                resultEl.append(list);
            }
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
                '<div class="form-group"><label><span>Usuarios seleccionados:</span> ' + selected.length + '</label>' +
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

    const batchText = smsText;

    function batchHint() {
        return '<small>' + (state.user.userActions?.export === false
            ? batchText('Sin exportación. Indique todas las contraseñas.', '没有导出权限，请为每个账户提供密码。')
            : batchText('Las contraseñas se entregan en Excel. Guarde el archivo en un lugar seguro.', '密码通过 Excel 交付，请妥善保管文件。')) + '</small>';
    }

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

    async function exportUsers(button = document.getElementById("users-export")) {
        if (button?.disabled) return;
        if (button) button.disabled = true;
        try {
            const qs = document.getElementById('page-content').dataset.usersQuery;
            if (qs == null) return;
            var response = await fetch('/api/users/export?' + qs, { credentials: 'include' });
            if (!response.ok) {
                var data = await response.json().catch(function() { return {}; });
                throw new Error(data.error || 'Error al exportar');
            }
            var blob = await response.blob();
            const name = 'usuarios_' + new Date().toISOString().slice(0,10) + '.xlsx';
            const { native } = await downloadBlob(blob, name);
            if (!native) showToast('Exportacion completada', 'success');
        } catch (err) {
            showToast(err.message, 'error');
        } finally {
            if (button) button.disabled = false;
        }
    }

    function cancelSearch() {
        clearTimeout(_userSearchTimer);
        ++_userListRequest;
    }

    return {
        renderUsers, refreshAgentPools, cancelSearch,
        invalidateRoles() { CUSTOM_ROLES_CACHE = null; },
        handlers: {
            debounceRenderUsers, showAddUserModal, showEditUserModal, deleteUser,
            handleAddUser, handleEditUser, releaseUserExtension, updateAgentExtension,
            toggleApiConfig, onBulkUserSelect, toggleAllUsers, bulkDeleteUsers,
            showBulkCreateModal, handleBulkCreate, handleBulkImport, parseBulkUsersText,
            showBulkPasswordModal, handleBulkPassword, exportUsers
        }
    };
}
