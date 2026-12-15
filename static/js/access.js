// Country delegation is staged. Employee grants apply immediately on the server.
async function openAccountAccess(uid) {
    try {
        const url = '/api/access/' + uid;
        const d = await api(url);
        const readonly = d.leader && state.user.role !== 'admin';
        const entries = Object.entries(d.actions);
        const grid = Object.entries(d.options).map(([id, name]) => {
            const boxes = entries.map(([action, title]) => {
                const checked = d.rights.some(([a, b]) => a === action && b === id);
                return '<td><label><input type="checkbox" data-action="' + action + '" value="' + id +
                    '" aria-label="' + title + '" style="width:18px;height:18px" ' +
                    (checked ? 'checked ' : '') + (readonly ? 'disabled' : '') + '></label></td>';
            });
            return '<tr><td>' + escapeHtml(name) + '</td>' + boxes.join('') + '</tr>';
        });
        const history = d.history.map(row => '<li>' + escapeHtml(row.created_at) + ' VE · ID ' +
            row.actor_id + '<br>' + escapeHtml(row.previous) + ' → ' + escapeHtml(row.current_grants) + '</li>');
        const target = (window._users || []).find(u => u.id === uid) || state.user;
        showModal((d.leader ? 'Países autorizados · ' : 'Acceso de lectura · ') + target.username,
            '<form id="access-form"><p class="text-secondary">' +
            (d.leader ? 'Permisos para futuras asignaciones. No cambian los envíos ni las llamadas actuales.'
                : 'Solo los miembros y datos seleccionados. Sin envíos, exportación ni grabaciones.') +
            '</p><div class="table-container" style="max-height:48vh;overflow:auto"><table><thead><tr><th>' +
            (d.leader ? 'País' : 'Miembro') + '</th>' + entries.map(([, title]) => '<th>' + title + '</th>').join('') +
            '</tr></thead><tbody>' + grid.join('') + '</tbody></table></div>' +
            '<details style="overflow-wrap:anywhere"><summary>Últimos cambios (' + history.length + ')</summary><ul>' +
            history.join('') + '</ul></details><div class="modal-footer">' +
            '<button type="button" class="btn btn-secondary" onclick="hideModal()">Cerrar</button>' +
            (readonly ? '' : '<button type="submit" class="btn btn-primary">Guardar</button>') + '</div></form>');
        document.getElementById('access-form').onsubmit = async event => {
            event.preventDefault();
            if (readonly) return;
            const rights = Array.from(event.target.querySelectorAll('input:checked'), el => [el.dataset.action, el.value]);
            try {
                await api(url, {method: 'PUT', body: {rights, previous: d.rights, team: d.team}});
                hideModal();
                showToast('Accesos guardados', 'success');
            } catch (err) { showToast(err.message, 'error'); }
        };
    } catch (err) { showToast(err.message, 'error'); }
}

async function renderAgentReport(container) {
    container.innerHTML = '<h1>Actividad autorizada</h1><p>Solo lectura · Hora de Venezuela · Sin datos de destinatarios ni grabaciones</p><div class="card" style="padding:18px"></div>';
    const card = container.querySelector('.card');
    try {
        const {options, today} = await api('/api/agent/report');
        if (!options.length) {
            card.textContent = 'No tiene miembros asignados. Contacte al administrador de su equipo.';
            return;
        }
        card.innerHTML = '<div style="display:flex;gap:12px;flex-wrap:wrap"><select aria-label="Miembro y actividad"></select>' +
            '<input aria-label="Fecha" type="date"><button class="btn btn-primary">Consultar</button></div><section></section>';
        const select = card.querySelector('select');
        const date = card.querySelector('input');
        const results = card.querySelector('section');
        options.forEach((r, i) => select.add(new Option(r.username + ' · ' + r.label, i)));
        date.value = today;
        let sequence = 0;
        async function load(page) {
            const seq = ++sequence;
            const item = options[select.selectedIndex];
            const args = new URLSearchParams({day: date.value, member: item.id, kind: item.capability, page});
            results.textContent = 'Consultando…';
            try {
                const {rows, total} = await api('/api/agent/report?' + args);
                if (seq !== sequence) return;
                const keys = ['fecha', ...Object.keys(rows[0] || {}).filter(k => k !== 'fecha')];
                results.innerHTML = '<p>' + total + ' registros · Página ' + page + '</p>' +
                    (rows.length ? '<div class="table-container"><table><thead><tr>' +
                    keys.map(k => '<th>' + escapeHtml(k) + '</th>').join('') + '</tr></thead><tbody>' +
                    rows.map(r => '<tr>' + keys.map(k => '<td>' + escapeHtml(String(r[k] ?? '')) + '</td>').join('') +
                    '</tr>').join('') + '</tbody></table></div>' : '');
                for (const [delta, label] of [[-1, 'Anterior'], [1, 'Siguiente']]) {
                    if (delta === -1 ? page === 1 : page * 50 >= total) continue;
                    const btn = document.createElement('button');
                    btn.className = 'btn btn-secondary';
                    btn.textContent = label;
                    btn.onclick = () => load(page + delta);
                    results.append(btn);
                }
            } catch (err) { if (seq === sequence) results.textContent = err.message; }
        }
        select.onchange = date.onchange = card.querySelector('button').onclick = () => load(1);
        await load(1);
    } catch (err) { card.textContent = err.message; }
}
