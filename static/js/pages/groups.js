import { api } from '../core/api.js';
import { escapeHtml } from '../core/format.js';

export function createPage({
    loadingHtml, showModal, hideModal, showToast, panelConfirm
}) {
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

    return { renderGroups, handlers: {
        showAddGroupModal, handleAddGroup, showEditGroupModal, handleEditGroup, deleteGroup
    } };
}
