// One role-aware editor. Each tab has its own save to avoid incidental grants.
async function showPermModal(uid, onSaved) {
    const url = '/api/users/' + uid + '/policy';
    try {
        const d = await api(url);
        const {config: cfg, role, parent, home, team, extension} = d.previous;
        const leader = role === 'team_admin';
        const analyst = role === 'data_agent';
        const self = uid === state.user.id;
        const data = analyst && d.active ? await api('/api/access/' + uid) : null;
        const flags = d.management;
        const disabled = mode => (!d.active || self || !team || (!d.root && parent[mode] === false)) ? 'disabled' : '';
        const check = (name, title, on, lock = '') =>
            '<label class="perm-line"><input type="checkbox" name="' + name + '" ' +
            (on ? 'checked ' : '') + lock + '>' + escapeHtml(title) + '</label>';
        const number = (key, title, mode) => '<label>' + title +
            '<input type="number" min="0" max="2147483647" required name="' + key + '" value="' +
            (cfg[key] || 0) + '" ' + disabled(mode) + '></label>';
        const tabs = [];
        function tab(title, html, save) { tabs.push({title, html, save}); }
        const putPolicy = changes => api(url, {method:'PUT',body:{previous:d.previous, changes}});
        const labels = Object.fromEntries(PERM_ITEMS.map(p => [p.key,p.label]));
        labels.email = 'Correos';
        const pages = d.pages.map(key => check(key, labels[key] || key, d.menu.includes(key), d.root ? '' : 'disabled'));
        const menu = analyst ? '<p>Actividad autorizada · Solo lectura. La pestaña Datos controla los informes visibles.</p>'
            : '<p>Visibilidad del menú. Los permisos de envío y llamada se administran por separado.</p>' +
            (d.root ? '<button type="button" data-all="1">Seleccionar todo</button> <button type="button" data-all="0">Deseleccionar todo</button>' : '') +
            '<div class="perm-grid">' + pages.join('') + '</div>';
        if (leader) {
            const grid = Object.entries(d.countries).map(([cc,name]) =>
                '<tr><td>' + name + '</td>' + ['voice','sms'].map(ch => {
                    const list = cfg[ch+'_countries'] || [home];
                    return '<td>' + check(ch+'_'+cc, '', list.includes(cc), disabled(ch)) + '</td>';
                }).join('') + '<td><input class="form-control" type="number" min="0" max="2147483647" required ' +
                    'aria-label="SMS diarios por miembro · ' + name + '" name="sms_cap_' + cc + '" value="' +
                    (cfg['sms_cap_'+cc] || 0) + '" ' + disabled('sms') + '></td></tr>').join('');
            const staged = !cfg.sms_countries && d.staged.length ?
                '<p>Propuesta anterior sin activar: ' + d.staged.map(([k,v]) => (k === 'delegate_sms' ? 'SMS ' : 'Voz ') + escapeHtml(v)).join(', ') +
                '. Marque los países que desea autorizar.</p>' : '';
            tab('Servicios', '<p>' + (cfg.sms_countries ? 'Delegación activa' : 'Se mantiene el país heredado') +
                ' · ' + d.members + ' miembros activos. Los cambios limitan las rutas del equipo. No asignan teléfonos automáticamente.</p>' +
                staged + '<div class="perm-scroll"><table><thead><tr><th>País</th><th>Telefonía</th><th>SMS</th><th>SMS diarios por miembro</th></tr></thead><tbody>' + grid +
                '</tbody></table></div>' + check('cross','Permitir otros países', cfg.cross !== false, disabled('cross')) +
                '<div class="perm-grid">' + number('sms_cap','SMS diarios por miembro · todos los países','sms') + number('mail_cap','Tope diario de correos por miembro','mail') +
                '</div><p>0 = sin límite adicional. Cada país tiene su propio cupo según la ruta SMS. El tope total se comparte entre países. Día de Venezuela.</p>', self || !d.active ? null : form => {
                    const changes = {cross:form.elements.cross.checked};
                    for (const ch of ['sms','voice']) {
                        changes[ch+'_countries'] = Object.keys(d.countries).filter(cc => form.elements[ch+'_'+cc].checked);
                    }
                    for (const cc of Object.keys(d.countries)) {
                        const key = 'sms_cap_' + cc;
                        changes[key] = Number(form.elements[key].value);
                    }
                    for (const k of ['sms_cap','mail_cap']) changes[k] = Number(form.elements[k].value);
                    if (!confirm('Aplicar a ' + d.members + ' miembros activos. Las rutas no autorizadas quedarán bloqueadas.')) return false;
                    return putPolicy(changes);
                });
            tab('Gestión','<p>La liquidación requiere Ver costos del equipo y no permite exportar. El administrador deberá actualizar la página al recibir el permiso.</p><div class="perm-grid">' +
                Object.entries(flags).map(([k,v]) => check(k,v,k==='settlement' ? cfg[k]===true : cfg[k] !== false,disabled(k))).join('') + '</div>',
                self || !d.active ? null : form => putPolicy(Object.fromEntries(Object.keys(flags).map(k=>[k,form.elements[k].checked]))));
        } else if (role === 'team_member') {
            const route = (ch, title, list) => {
                const current = cfg[ch+'_country'] || home;
                const opts = list.map(r => '<option value="' + r.country + ':' + r.id + '" ' +
                    (r.ready === false ? 'disabled' : '') + '>' + d.countries[r.country] + ' · ' +
                    escapeHtml(r.name || r.number) + (r.ready === false ? ' (incompleto)' : '') + '</option>');
                return '<fieldset ' + disabled(ch) + '>' + check(ch,title,cfg[ch] !== false) +
                    '<select name="' + ch + '_route"><option value="">Conservar · ' +
                    escapeHtml((current || 'Sin país').toUpperCase()) + ' · ' +
                    escapeHtml(ch === 'voice' ? extension || 'Sin extensión' : d.sms_name || 'Sin canal') +
                    '</option>' + (ch === 'voice' && extension ? '<option value="release">Liberar extensión y desactivar</option>' : '') + opts.join('') + '</select>' +
                    (d.effective[ch] === false && cfg[ch] !== false ? '<small>País bloqueado por el equipo</small>' : '') +
                    '</fieldset>';
            };
            tab('Servicios', '<p>Solo se guardan los cambios. Desactivar telefonía conserva la extensión. La tarifa de la cuenta no cambia al elegir otra ruta.</p>' +
                route('voice','Telefonía',d.extensions) + route('sms','SMS',d.channels) +
                check('mail','Correo',cfg.mail !== false,disabled('mail')) +
                '<div class="perm-grid">' + number('sms_limit','Límite adicional de SMS','sms') + number('mail_limit','Límite adicional de correos','mail') +
                '</div><p>0 = sin límite adicional. Límites diarios · SMS total ' + (d.limits.sms || 'sin límite') +
                ' · SMS ' + escapeHtml((d.effective.sms_country || '').toUpperCase()) + ' ' + (d.country_cap || 'sin límite adicional') +
                ' · Correos ' + (d.limits.mail || 'sin límite') + '</p>', !d.active || !team ? null : form => {
                    const changes = {};
                    for (const ch of ['voice','sms','mail']) {
                        if (disabled(ch)) continue;
                        const on = form.elements[ch].checked;
                        if (on !== (cfg[ch] !== false)) changes[ch] = on;
                        const selected = form.elements[ch+'_route']?.value;
                        if (ch === 'voice' && selected === 'release') {
                            changes.voice = false;
                            changes.extension = 0;
                        } else if (on && selected) {
                            const [cc, id] = selected.split(':');
                            changes[ch+'_country'] = cc;
                            changes[ch==='sms' ? 'channel_id' : 'extension'] = Number(id);
                        }
                        const k = ch+'_limit';
                        if (form.elements[k] && Number(form.elements[k].value) !== (cfg[k] || 0)) changes[k] = Number(form.elements[k].value);
                    }
                    return Object.keys(changes).length ? putPolicy(changes) : true;
                });
        } else if (data) {
            if (data.team !== team || data.leader) throw new Error('El equipo cambió. Abra Permisos de nuevo.');
            const bundle = data.bundle;
            const rows = Object.entries(data.options).map(([id,name]) => {
                const existing = data.rights.filter(([key,mid]) => mid === id && bundle.includes(key));
                const partial = existing.length > 0 && existing.length < bundle.length;
                return '<label class="perm-line"><input type="checkbox" name="member" value="'+id+'" ' +
                    (partial ? 'data-partial ' : existing.length ? 'checked ' : '') + disabled('data') + '>' +
                    '<span>'+escapeHtml(name)+'</span>' + (partial ? '<small>Acceso parcial anterior</small>' : '') + '</label>';
            });
            tab('Datos','<p>Seleccione agentes para consultar SMS y correos con destinatario y contenido, llamadas locales y grabaciones. ' +
                (bundle.includes('read_export') ? 'Incluye exportación de informes sin destinatarios ni mensajes.' : 'Exportación bloqueada por el equipo.') +
                '</p><input class="form-control" type="search" placeholder="Buscar agente">' +
                '<button type="button" class="btn btn-secondary btn-sm" data-all="1" '+disabled('data')+'>Seleccionar visibles</button> ' +
                '<button type="button" class="btn btn-secondary btn-sm" data-all="0" '+disabled('data')+'>Deseleccionar visibles</button>' +
                '<div class="perm-scroll">'+rows.join('')+'</div>',disabled('data') ? null : form => {
                    const rights = [...form.querySelectorAll('[name=member]')].flatMap(box => {
                        if (box.indeterminate) return data.rights.filter(([k,id]) => id===box.value && bundle.includes(k));
                        return box.checked ? bundle.map(key => [key,box.value]) : [];
                    });
                    return api('/api/access/'+uid,{method:'PUT',body:{team,rights,previous:data.rights}});
                });
        }
        tab('Menú',menu,d.root && !analyst ? form => api('/api/permissions/'+uid,{method:'PUT',body:{
            permissions:d.pages.filter(k=>form.elements.namedItem(k).checked),previous:d.previous.permissions}}) : null);
        if (d.history.length) tab('Historial',d.history.map(h => '<p>'+escapeHtml(h.created_at)+' VE · ID '+h.actor_id+
            '<br>'+escapeHtml(h.previous)+' → '+escapeHtml(h.current_grants)+'</p>').join(''));
        showModal('Permisos de ' + d.name, '<div id="perm-panel"><nav></nav><section></section></div>');
        const panel = document.getElementById('perm-panel');
        const area = panel.querySelector('section');
        function draw(index) {
            const item = tabs[index];
            panel.querySelectorAll('nav button').forEach((b,i)=>b.classList.toggle('btn-primary',index===i));
            area.innerHTML = '<form>'+item.html+'<div class="modal-footer"><button type="button" class="btn btn-secondary" onclick="hideModal()">Cerrar</button>' +
                (item.save ? '<button type="submit" class="btn btn-primary">Guardar '+item.title+'</button>' : '') + '</div></form>';
            const form = area.querySelector('form');
            function syncExtras() {
                if (leader && item.title === 'Gestión') {
                    const box = form.elements.settlement;
                    if (box) {
                        box.disabled = !!disabled('settlement') || !form.elements.cost.checked;
                        if (!form.elements.cost.checked) box.checked = false;
                    }
                }
            }
            for (const box of form.querySelectorAll('[data-partial]')) box.indeterminate = true;
            function refresh() {
                syncExtras();
                for (const box of form.querySelectorAll('[data-partial]'))
                    box.parentElement.querySelector('small').hidden = !box.indeterminate;
            }
            refresh();
            form.oninput = e => {
                if (e.target.type === 'checkbox') refresh();
                if (e.target.type === 'search') {
                    const term = e.target.value.trim().toLowerCase();
                    for (const box of form.querySelectorAll('[name=member]')) {
                        const label = box.parentElement;
                        label.style.display = label.querySelector('span').textContent.toLowerCase().includes(term) ? '' : 'none';
                    }
                } else form.dataset.dirty = 1;
            };
            form.querySelectorAll('[data-all]').forEach(b=>b.onclick=()=>{
                for (const box of form.querySelectorAll('input[type=checkbox]:enabled')) {
                    if (box.parentElement.style.display === 'none') continue;
                    box.indeterminate = false;
                    box.checked = b.dataset.all==='1';
                }
                refresh();
                form.dataset.dirty = 1;
            });
            form.onsubmit = async e => {
                e.preventDefault();
                if (!item.save) return;
                const submit = form.querySelector('[type=submit]');
                submit.disabled = true;
                try {
                    if (await item.save(form) === false) return;
                    hideModal();
                    showToast('Permisos guardados','success');
                    if (onSaved) onSaved();
                    else renderUsers(document.getElementById('page-content'));
                } catch (err) { showToast(err.message,'error'); }
                finally { submit.disabled = false; }
            };
        }
        tabs.forEach((tab,i)=>{
            const b = document.createElement('button');
            b.className = 'btn btn-sm'; b.textContent = tab.title;
            b.onclick = ()=>{ if (!area.querySelector('form').dataset.dirty || confirm('¿Descartar cambios sin guardar?')) draw(i); };
            panel.querySelector('nav').append(b);
        });
        draw(0);
    } catch (err) { showToast(err.message,'error'); }
}

async function renderAgentReport(container, page) {
    container.innerHTML = '<h1>Actividad autorizada</h1><p>Solo lectura · Hora de Venezuela · Datos según permisos</p><div class="card" style="padding:18px"></div>';
    const card = container.querySelector('.card');
    try {
        const {options, today} = await api('/api/agent/report');
        if (!card.isConnected) return;
        const routes = {records:'read_sms', 'email-records':'read_mail'};
        for (const [id, capability] of Object.entries(routes)) {
            const link = document.querySelector('.sidebar-nav [data-page="'+id+'"]');
            const granted = options.some(o => o.capability === capability);
            const menu = state.user.sidebar;
            link.style.display = (Array.isArray(menu) ? menu.includes(id) : granted) ? 'flex' : 'none';
            link.classList.toggle('active', granted && page === id);
            if (granted) {
                link.href = '#/'+id;
                link.removeAttribute('aria-disabled');
                link.title = 'Solo miembros autorizados';
            } else {
                link.removeAttribute('href');
                link.setAttribute('aria-disabled','true');
                link.title = 'Sin miembros asignados';
            }
        }
        if (!options.length) {
            card.textContent = 'No tiene miembros asignados. Contacte al administrador de su equipo.';
            return;
        }
        card.innerHTML = '<div style="display:flex;gap:12px;flex-wrap:wrap"><select class="form-control" aria-label="Actividad"></select>' +
            '<select class="form-control" aria-label="Miembro"></select><input class="form-control" aria-label="Fecha" type="date" required>' +
            '<button class="btn btn-primary">Consultar</button></div><section></section>';
        const [kind, select] = card.querySelectorAll('select');
        const date = card.querySelector('input');
        const results = card.querySelector('section');
        const activities = new Map(options.map(r => [r.capability, r.label]));
        activities.forEach((label, key) => kind.add(new Option(label, key)));
        if (activities.has(routes[page])) kind.value = routes[page];
        function members() {
            select.replaceChildren(new Option('Todos los autorizados', 'all'));
            options.filter(r => r.capability === kind.value).forEach(r => select.add(new Option(r.username, r.id)));
        }
        members();
        date.value = today;
        let sequence = 0;
        async function load(page) {
            const seq = ++sequence;
            results.replaceChildren();
            if (!date.reportValidity()) return;
            const summary = select.value === 'all';
            const item = options.find(r => r.capability === kind.value && String(r.id) === select.value);
            const args = new URLSearchParams({day: date.value, member: select.value, kind: kind.value, page});
            results.textContent = 'Consultando…';
            try {
                const {rows, total} = await api('/api/agent/report?' + args);
                if (seq !== sequence) return;
                if (summary) {
                    results.innerHTML = '<p>' + rows.length + ' miembros · ' + total + ' registros</p>' +
                        '<div class="table-container"><table><thead><tr><th>Miembro</th><th>Registros</th><th>Acción</th></tr></thead><tbody>' +
                        rows.map(r => '<tr><td>' + escapeHtml(r.username) + '</td><td>' + r.registros +
                            '</td><td><button class="btn btn-secondary btn-sm">Ver detalle</button></td></tr>').join('') +
                        '</tbody></table></div>';
                    results.querySelectorAll('button').forEach((button, i) => button.onclick = () => {
                        select.value = String(rows[i].id);
                        if (select.value) load(1);
                        else results.textContent = 'Los permisos cambiaron. Actualice la página.';
                    });
                    return;
                }
                const keys = ['fecha', ...Object.keys(rows[0] || {}).filter(k => k !== 'fecha')];
                results.innerHTML = '<button class="btn btn-secondary btn-sm" data-summary>Volver al resumen</button>' +
                    '<p>' + escapeHtml(item.username) + ' · ' + escapeHtml(date.value) + ' VE · ' + total +
                    ' registros · Página ' + page + ' de ' + Math.max(1,Math.ceil(total/50)) + '</p>' +
                    (rows.length ? '<div class="table-container"><table><thead><tr>' +
                    keys.map(k => '<th>' + escapeHtml(k) + '</th>').join('') + '</tr></thead><tbody>' +
                    rows.map(r => '<tr>' + keys.map(k => '<td style="white-space:pre-wrap;overflow-wrap:anywhere;max-width:480px">' + escapeHtml(String(r[k] ?? '')) + '</td>').join('') +
                    '</tr>').join('') + '</tbody></table></div>' : '');
                results.querySelector('[data-summary]').onclick = () => { select.value = 'all'; load(1); };
                if (item.export && total) {
                    const link = document.createElement('a');
                    link.className = 'btn btn-secondary';
                    link.href = '/api/agent/report?' + args + '&export=1';
                    link.textContent = 'Exportar día';
                    results.append(link);
                }
                rows.forEach((row,i)=>{
                    if (!row.grabacion) return;
                    const cell = results.querySelectorAll('tbody tr')[i].cells[keys.indexOf('grabacion')];
                    const button = document.createElement('button');
                    button.type = 'button';
                    button.className = 'btn btn-secondary btn-sm';
                    button.textContent = 'Reproducir';
                    cell.replaceChildren(button);
                    button.onclick = async ()=>{
                        try {
                            const data = await api('/api/agent/report?' + args + '&record=' + row.grabacion);
                            const audio = document.createElement('audio');
                            audio.src = data.url;
                            audio.controls = true;
                            cell.replaceChildren(audio);
                        } catch (err) { showToast(err.message,'error'); }
                    };
                });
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
        kind.onchange = () => {
            const route = Object.keys(routes).find(k => routes[k] === kind.value) || 'agent-report';
            history.replaceState(null, '', '#/'+route);
            for (const link of document.querySelectorAll('.sidebar-nav [data-page]'))
                link.classList.toggle('active', link.dataset.page === route);
            members();
            load(1);
        };
        select.onchange = date.onchange = card.querySelector('button').onclick = () => load(1);
        const reset = document.createElement('button');
        reset.className = 'btn btn-secondary';
        reset.textContent = 'Hoy';
        reset.onclick = () => { date.value = todayLocalStr(); load(1); };
        date.after(reset);
        await load(1);
    } catch (err) { card.textContent = err.message; }
}

// Administrative reports and single-field team updates.
function renderOperations(container, view = 'staff') {
    if (state.user?.role !== 'admin') return;
    container.innerHTML = '<div class="flex-between mb-4"><h1>Control operativo</h1>' +
        '<button class="btn btn-secondary" id="ops-back">Volver a Usuarios</button></div>' +
        '<div class="card" style="padding:18px"><form class="filter-row filter-row-multi">' +
        '<select aria-label="Vista" class="form-control" name="view"><option value="staff">Rutas y límites</option>' +
        '<option value="audit">Auditoría de permisos</option><option value="channels">Estado de canales</option><option value="archive">Infinity · Historial CDR</option></select>' +
        '<label>Desde (VE)<input class="form-control" name="start" type="date" required></label>' +
        '<label>Hasta (VE)<input class="form-control" name="end" type="date" required></label>' +
        '<input type="search" class="form-control" name="q" aria-label="Buscar cuenta o equipo" placeholder="Cuenta o equipo">' +
        '<button class="btn btn-primary">Consultar</button></form><section></section></div>';
    const form = container.querySelector('form');
    const {start, end, q} = form.elements;
    const output = container.querySelector('section');
    const viewer = state.user;
    start.value = end.value = todayLocalStr();
    container.querySelector('#ops-back').onclick = () => renderUsers(container);
    const text = v => escapeHtml(String(v ?? '—'));
    const route = (r,k) => (r[k] ? '' : 'Bloqueado · ') + text(r[k+'_country']?.toUpperCase() || 'Sin país');
    const cap = n => n || 'Sin tope';
    let sequence = 0;
    async function load(page = 1) {
        const request = ++sequence;
        const args = new URLSearchParams({view, page, date_from:start.value, date_to:end.value, q:q.value});
        output.textContent = 'Consultando…';
        try {
            const data = await api('/api/admin/operations?' + args);
            if (request !== sequence || viewer !== state.user || !output.isConnected) return;
            let rows = data.rows, columns, note, cells;
            if (view === 'staff') {
                const search = q.value.trim().toLowerCase();
                rows = rows.filter(r => (r.username+' '+r.team).toLowerCase().includes(search));
                columns = ['','Equipo','Miembro','Telefonía','Extensión','SMS','Canal SMS','Tope país','Tope total','Correo','Adicional SMS / correo',''];
                note = 'Configuración actual · Límites diarios por miembro. Se aplican ambos topes de SMS.';
                cells = r => [r.is_active ? '<input type="checkbox" aria-label="Seleccionar cuenta '+r.id+'" data-member="'+r.id+'">' : '',text(r.team),text(r.username)+(r.is_active ? '' : ' · Inactivo'),route(r,'voice'),text(r.extnumber || '—'),
                    route(r,'sms'),text(r.channel || 'Sin canal'),cap(r.country_cap),cap(r.total_cap),r.mail ? 'Permitido' : 'Bloqueado',cap(r.sms_limit)+' / '+cap(r.mail_limit),
                    '<button class="btn btn-secondary btn-sm" data-uid="'+r.id+'">Permisos</button>'];
            } else if (view === 'archive') {
                columns = ['Inicio VE','País','Extensión','Equipo','Cuenta','Vínculo','Conectada','Segundos'];
                const syncLabels = {recent:'Al día',delayed:'Con retraso',not_synced:'Sin sincronizar',invalid:'Revisar fechas'};
                const sync = data.progress.map(r => {
                    const color = r.status === 'recent' ? 'success' : 'danger';
                    const until = r.until ? ' · hasta '+text(r.until)+' VE' : '';
                    const lag = Number.isInteger(r.lag_minutes) ? ' · '+r.lag_minutes+' min' : '';
                    return '<strong style="color:var(--'+color+')">'+text(r.country.toUpperCase())+' · '+
                        text(syncLabels[r.status] || 'Sin verificar')+'</strong>'+until+lag;
                }).join('<br>');
                note = 'GetBill · Página '+page+' · '+data.total+' llamadas · '+data.matched+
                    ' con cuenta · '+data.answered+' conectadas · '+data.seconds+' s.'+
                    '<br>Sincronización actual por país (independiente del filtro) · Alerta a partir de 25 min de retraso.<br>'+
                    (sync || 'Sin rutas de Infinity activas y configuradas.')+
                    '<br>Sin historial previo no se asigna la cuenta actual. No afecta a la liquidación.';
                const labels = {unknown:'Sin historial',matched:'Verificado',conflict:'Revisar',unassigned:'Sin asignar'};
                cells = r => [text(r.start),text(r.country),text(r.extension),text(r.team_name),text(r.account_name),
                    text(labels[r.binding]),r.answered ? 'Sí' : 'No',r.seconds];
            } else if (view === 'audit') {
                columns = ['Fecha VE','Operador','Cuenta','Equipo','Cambios'];
                note = 'Permisos de cuenta, menú, servicios y datos · Página ' + page;
                cells = r => [text(r.created_at),text(r.actor),text(r.subject),text(r.team),
                    '<details><summary>Comparar</summary><div style="max-width:420px;white-space:normal;overflow-wrap:anywhere">' +
                    '<strong>Antes</strong> '+text(r.previous)+'<br><strong>Después</strong> '+text(r.current_grants)+'</div></details>'];
            } else {
                columns = ['Canal','País de ruta','Registros','Fallidos','% fallidos','Sin conexión','En curso','Pendiente más antiguo (VE)','Estado'];
                note = 'Solo actividad del período. Sin conexión incluye ocupado, cancelado y sin respuesta. Los pendientes no confirman una avería. Sin consultas al proveedor.';
                cells = r => [text(r.channel),text(r.country.toUpperCase() || '—'),r.total,r.failed,
                    r.total ? (100*r.failed/r.total).toFixed(2)+'%' : '—', r.channel==='Infinity' ? r.unanswered || 0 : '—',
                    r.pending,text(r.oldest), (r.channel==='Correo' && data.mail_paused ? 'SMTP pausado · ' : '') +
                    (r.failed ? '<strong style="color:var(--danger)">Revisar</strong>' : r.total ? 'Sin fallos registrados' : 'Sin actividad')];
            }
            output.innerHTML = '<p class="text-secondary" style="margin:16px 0">'+note+'</p><div class="table-container"><table><thead><tr>'+
                columns.map(c=>'<th>'+c+'</th>').join('')+'</tr></thead><tbody>'+
                (rows.map(r=>'<tr>'+cells(r).map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('') ||
                    '<tr><td colspan="'+columns.length+'">Sin registros</td></tr>')+'</tbody></table></div>';
            if (view === 'staff') bulkStaffControls(output,rows,load);
            output.querySelectorAll('[data-uid]').forEach(b=>b.onclick=()=>showPermModal(Number(b.dataset.uid),()=>load(page)));
            if (view === 'audit' || view === 'archive') {
                for (const [offset,label] of [[-1,'Anterior'],[1,'Siguiente']]) {
                    if (offset < 0 ? page === 1 : !data.more) continue;
                    const button = document.createElement('button');
                    button.className = 'btn btn-secondary btn-sm';
                    button.textContent = label;
                    button.onclick = () => load(page+offset);
                    output.append(button);
                }
            }
        } catch (err) { if (request === sequence) output.textContent = err.message; }
    }
    form.onsubmit = e => { e.preventDefault(); load(); };
    form.elements.view.onchange = () => {
        view = form.elements.view.value;
        for (const input of [start,end]) {
            input.disabled = view === 'staff';
            input.parentElement.style.display = input.disabled ? 'none' : '';
        }
        q.placeholder = view === 'archive' ? 'Equipo, cuenta, país o extensión' : 'Cuenta o equipo';
        q.style.display = view === 'channels' ? 'none' : '';
        load();
    };
    form.elements.view.value = view;
    form.elements.view.onchange();
}

function bulkStaffControls(output, rows, reload) {
    const bar = document.createElement('div');
    bar.className = 'filter-row filter-row-multi';
    bar.innerHTML = '<button type="button" class="btn btn-secondary">Seleccionar visibles</button>' +
        '<select class="form-control" aria-label="Permiso por lote"><option value="sms">SMS</option>' +
        '<option value="voice">Telefonía</option><option value="mail">Correo</option>' +
        '<option value="sms_limit">Límite SMS adicional</option><option value="mail_limit">Límite correo adicional</option></select>' +
        '<select class="form-control" aria-label="Acción"><option value="off">Desactivar</option><option value="on">Activar</option></select>' +
        '<label hidden>Límite diario (0 quita el adicional)<input class="form-control" type="number" min="0" max="2147483647" required></label>' +
        '<button type="button" class="btn btn-primary" disabled>Aplicar a 0</button>';
    output.prepend(bar);
    const [field, action] = bar.querySelectorAll('select');
    const limit = bar.querySelector('input');
    const [toggle, apply] = bar.querySelectorAll('button');
    const boxes = [...output.querySelectorAll('[data-member]')];
    const selected = () => rows.filter(r => boxes.some(b => b.checked && Number(b.dataset.member) === r.id));
    field.onchange = () => {
        action.hidden = field.value.endsWith('_limit');
        limit.parentElement.hidden = !action.hidden;
        limit.value = '';
    };
    function sync() {
        const n = selected().length;
        apply.textContent = 'Aplicar a ' + n;
        apply.disabled = !n;
        toggle.textContent = n && n === boxes.length ? 'Deseleccionar' : 'Seleccionar visibles';
    }
    boxes.forEach(b => b.onchange = sync);
    toggle.onclick = () => {
        const on = boxes.some(b => !b.checked);
        boxes.forEach(b => b.checked = on);
        sync();
    };
    apply.onclick = async () => {
        const targets = selected();
        if (!targets.length || new Set(targets.map(r => r.team)).size !== 1) {
            return showToast('Seleccione miembros activos del mismo equipo', 'error');
        }
        if (action.hidden && !limit.reportValidity()) return;
        const value = action.hidden ? limit.valueAsNumber : action.value === 'on';
        const label = action.hidden ? String(value) : action.selectedOptions[0].text;
        const names = targets.slice(0,8).map(r => r.username).join(', ') + (targets.length > 8 ? '…' : '');
        if (!confirm(targets[0].team + ' · ' + targets.length + ' miembros\n' + names + '\n' +
            field.selectedOptions[0].text + ' · ' + label + '\nSe conservan las rutas y extensiones.')) return;
        apply.disabled = true;
        try {
            const members = targets.map(({id,version}) => ({id,version}));
            const data = await api('/api/admin/operations/staff',{method:'PUT',body:{members,field:field.value,value}});
            showToast('Cuentas modificadas: ' + data.changed, 'success');
            if (bar.isConnected) await reload();
        } catch (err) { showToast(err.message,'error'); }
        finally { sync(); }
    };
}
