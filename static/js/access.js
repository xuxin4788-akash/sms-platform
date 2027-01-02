// One role-aware editor. Each tab has its own save to avoid incidental grants.
async function showPermModal(uid, onSaved) {
    const url = '/api/users/' + uid + '/policy';
    try {
        const d = await api(url);
        const {config: cfg, role, parent, team, extension} = d.previous;
        const leader = role === 'team_admin';
        const training = role === 'trainer';
        const analyst = role === 'data_agent' || training;
        const self = uid === state.user.id;
        const data = analyst && d.active ? await api('/api/access/' + uid) : null;
        const flags = d.management;
        const disabled = mode => (!d.active || self || !team || (!d.root && (parent[mode] === false || (mode === 'voice' && parent.manage === false)))) ? 'disabled' : '';
        const check = (name, title, on, lock = '') =>
            '<label class="perm-line"><input type="checkbox" name="' + name + '" ' +
            (on ? 'checked ' : '') + lock + '>' + escapeHtml(title) + '</label>';
        const number = (key, title, mode) => '<label>' + title +
            '<input type="number" min="0" max="2147483647" required name="' + key + '" value="' +
            (cfg[key] || 0) + '" ' + disabled(mode) + '></label>';
        const tabs = [];
        function tab(title, html, save) { tabs.push({title, html, save}); }
        const putPolicy = (changes, confirm_unlimited) =>
            api(url, {method:'PUT',body:{previous:d.previous, changes, confirm_unlimited}});
        function dailyCap(settings, cc) {
            if (!(settings.sms_countries || []).includes(cc)) return null;
            const caps = [settings.sms_cap, settings['sms_cap_'+cc]].filter(v => v > 0);
            return caps.length ? Math.min(...caps) : 0;
        }
        const labels = Object.fromEntries(PERM_ITEMS.map(p => [p.key,p.label]));
        labels.email = 'Correos';
        const pages = d.pages.map(key => check(key, labels[key] || key, d.menu.includes(key), d.root ? '' : 'disabled'));
        const menu = analyst ? '<p>Actividad autorizada · Solo lectura. La pestaña Datos controla los informes visibles.</p>'
            : '<p>Visibilidad del menú. Los permisos de envío y llamada se administran por separado.</p>' +
            (d.root ? '<button type="button" data-all="1">Seleccionar todo</button> <button type="button" data-all="0">Deseleccionar todo</button>' : '') +
            '<div class="perm-grid">' + pages.join('') + '</div>';
        if (leader) {
            const grid = Object.entries(d.countries).map(([cc,name]) =>
                '<tr><td data-ui>' + name + '</td>' + ['voice','sms'].map(ch => {
                    const list = cfg[ch+'_countries'] || [];
                    return '<td>' + check(ch+'_'+cc, '', list.includes(cc), disabled(ch)) + '</td>';
                }).join('') + '<td><input class="form-control" type="number" min="0" max="2147483647" required ' +
                    'aria-label="SMS diarios por miembro · ' + name + '" name="sms_cap_' + cc + '" value="' +
                    (cfg['sms_cap_'+cc] || 0) + '" ' + disabled('sms') + '></td><td><span data-ui data-cap="' + cc + '"></span></td></tr>').join('');
            const staged = !cfg.sms_countries && d.staged.length ?
                '<p>Propuesta anterior sin activar: ' + d.staged.map(([k,v]) => (k === 'delegate_sms' ? 'SMS ' : 'Voz ') + escapeHtml(v)).join(', ') +
                '. Marque los países que desea autorizar.</p>' : '';
            const personalSms = d.root ? '<label>' + smsText('Canal SMS personal del administrador','管理员本人短信通道') +
                '<select name="manager_channel_id"><option value="0">' + smsText('Sin canal','未绑定通道') + '</option>' +
                d.channels.map(r => '<option value="' + r.id + '"' + (cfg.manager_channel_id === r.id ? ' selected' : '') +
                    (r.ready ? '' : ' disabled') + '>' + escapeHtml(r.country.toUpperCase()+' · '+r.name) + '</option>').join('') +
                '</select></label>' : '';
            tab('Servicios', '<p>' + (cfg.sms_countries ? 'Delegación activa' : 'Sin países SMS autorizados') +
                ' · ' + d.members + ' miembros activos. Los cambios limitan las rutas del equipo. No asignan teléfonos automáticamente.</p>' +
                staged + personalSms + '<div class="perm-scroll"><table><thead><tr><th>País</th><th>Telefonía</th><th>SMS</th><th>SMS diarios por miembro</th><th>Máximo diario efectivo</th></tr></thead><tbody>' + grid +
                '</tbody></table></div>' +
                '<div class="perm-grid">' + number('sms_cap','SMS diarios por miembro · todos los países','sms') + number('mail_cap','Tope diario de correos por miembro','mail') +
                '</div><p>0 = sin límite adicional. Cada país tiene su propio cupo según la ruta SMS. El tope total se comparte entre países. Día de Venezuela.</p>', self || !d.active ? null : form => {
                    const changes = {};
                    const personal = form.elements.manager_channel_id;
                    if (personal && Number(personal.value) !== (cfg.manager_channel_id || 0) &&
                        (personal.value !== '0' || Array.from(personal.options).some(o => Number(o.value) === cfg.manager_channel_id)))
                        changes.manager_channel_id = Number(personal.value);
                    for (const ch of ['sms','voice']) {
                        changes[ch+'_countries'] = Object.keys(d.countries).filter(cc => form.elements[ch+'_'+cc].checked);
                    }
                    for (const cc of Object.keys(d.countries)) {
                        const key = 'sms_cap_' + cc;
                        changes[key] = Number(form.elements[key].value);
                    }
                    for (const k of ['sms_cap','mail_cap']) changes[k] = Number(form.elements[k].value);
                    if (!panelConfirm('Aplicar a ' + d.members + ' miembros activos. Las rutas no autorizadas quedarán bloqueadas.')) return false;
                    const newlyFree = Object.keys(d.countries).filter(cc =>
                        dailyCap(changes, cc) === 0 && dailyCap(cfg, cc) !== 0).sort();
                    if (newlyFree.length && !window.confirm(window.panelText(
                        '¿Permitir SMS sin límite diario por miembro en estos países?') +
                        '\n' + newlyFree.map(cc => window.panelText(d.countries[cc])).join(', '))) return false;
                    return putPolicy(changes, newlyFree);
                });
            if (d.root) tab(smsText('Importación de cartera','导入与规则'),
                check('case_import',smsText('Importar cartera y gestionar reglas','导入分案回款并管理规则'),
                    cfg.case_import === true, d.active ? '' : 'disabled'),
                d.active ? form => putPolicy({case_import:form.elements.case_import.checked}) : null);
            if (d.root) tab(smsText('Ingreso de personal','员工入职'),
                check('staff_onboarding',smsText('Habilitar contratación y capacitación','开启招聘与培训'),
                    cfg.staff_onboarding === true, d.active ? '' : 'disabled'),
                d.active ? form => putPolicy({staff_onboarding:form.elements.staff_onboarding.checked}) : null);
            if (d.root) tab(smsText('Navegador de trabajo','专用浏览器'),
                check('desktop_required',smsText('Exigir navegador de trabajo y cuenta vinculada','强制使用专用浏览器及本人绑定账号'),
                    cfg.desktop_required === true, d.active ? '' : 'disabled'),
                d.active ? form => putPolicy({desktop_required:form.elements.desktop_required.checked}) : null);
            if (d.root) tab(smsText('Turnos','签到监控'),
                check('work_watch', smsText('Exigir inicio de turno y verificar conexión','强制签到并开启在线心跳'), cfg.work_watch === true, d.active ? '' : 'disabled') +
                '<p>'+smsText('Solo para miembros de este equipo. Al activar, deben iniciar turno antes de trabajar. El almuerzo cierra la sesión y suspende la supervisión durante la pausa. Si supera los 70 minutos se avisa al Data Agent asignado.',
                '仅对本团队员工生效。开启后须先签到，午休签退会退出登录并暂停监控，超过 70 分钟提醒管辖的 Data Agent。')+'</p><p>'+smsText('Venezuela · El control termina a las 18:00. A las 02:00 se cierra la sesión de los empleados de todos los equipos, incluso sin control.', '委内瑞拉时间 18:00 停止监控。每天凌晨 2 点所有团队普通员工自动下线，未开启监控的团队也适用。')+'</p>',
                d.active ? form => putPolicy({work_watch:form.elements.work_watch.checked}) : null);
            tab('Gestión','<p>' + smsText('Para asignar extensiones también debe activar Gestionar cuentas.', '分配话机必须同时开启账户管理权限。') + '</p><p>La liquidación aparece al activar Ver costos del equipo y Consultar liquidación del equipo. El CSV requiere además Exportar datos.</p><div class="perm-grid">' +
                Object.entries(flags).map(([k,v]) => check(k,v,k==='settlement' ? cfg[k]===true : cfg[k] !== false,disabled(k))).join('') + '</div>',
                self || !d.active ? null : form => putPolicy(Object.fromEntries(Object.keys(flags).map(k=>[k,form.elements[k].checked]))));
        } else if (role === 'team_member') {
            const route = (ch, title, list) => {
                const current = d.effective[ch+'_country'];
                const opts = list.map(r => '<option value="' + r.country + ':' + r.id + '" ' +
                    (r.ready === false ? 'disabled' : '') + '>' + d.countries[r.country] + ' · ' +
                    escapeHtml(r.name || r.number) + (r.ready === false ? ' (incompleto)' : '') + '</option>');
                return '<fieldset ' + disabled(ch) + '>' + check(ch,title,cfg[ch] !== false) +
                    '<select name="' + ch + '_route"><option value="">Conservar · ' +
                    escapeHtml((current || 'Sin país').toUpperCase()) + ' · ' +
                    escapeHtml(ch === 'voice' ? extension || 'Sin extensión' : d.sms_name || 'Sin canal') +
                    '</option>' + (ch === 'voice' && extension ? '<option value="release">Liberar extensión y desactivar</option>' : '') + opts.join('') + '</select>' +
                    (!current ? '<small>'+smsText('Sin asignación','尚未绑定')+'</small>' : d.effective[ch] === false && cfg[ch] !== false ? '<small>País bloqueado por el equipo</small>' : '') +
                    '</fieldset>';
            };
            tab('Servicios', '<p>Solo se guardan los cambios. Desactivar telefonía conserva la extensión. La tarifa de la cuenta no cambia al elegir otra ruta.</p>' +
                route('voice','Telefonía',d.extensions) + route('sms','SMS',d.channels) +
                check('mail','Correo',cfg.mail !== false,disabled('mail')) +
                '<div class="perm-grid">' + number('mail_limit','Límite adicional de correos','mail') +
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
        } else if (training && data) {
            if (data.team !== team || data.leader) throw new Error('El equipo cambió. Abra Permisos de nuevo.');
            const lock = disabled('data') || disabled('manage');
            const allowExport = data.bundle.includes('read_export');
            tab('Datos',check('group_lead','Gestionar todas las cuentas de capacitación del equipo (líder)',data.group_lead,lock) +
                check('read_export','Permitir exportación si el equipo la autoriza',allowExport && data.read_export,lock || (allowExport?'':'disabled')) +
                '<h4>Cuentas de capacitación del equipo</h4>' +
                '<p>Esta lista se comparte entre todos los capacitadores del equipo. Guardar aquí actualiza las cuentas de capacitación para todo el equipo.</p>' +
                `<fieldset data-pool ${lock || !data.pool_enabled ? 'disabled style="opacity:.6"' : ''}></fieldset>`,
                lock ? null : form => saveTrainerPermissions(uid, data, form));
        } else if (data) {
            if (data.team !== team || data.leader) throw new Error('El equipo cambió. Abra Permisos de nuevo.');
            const bundle = data.bundle;
            const rows = Object.entries(data.options).map(([id,name]) => {
                const existing = data.rights.filter(([key,mid]) => mid === id && bundle.includes(key));
                const owner = data.other_leads?.[id];
                const badge = owner ? '<small hidden data-owner>'+smsText('Líder actual','当前组长')+
                    ' · <span translate="no">'+escapeHtml(owner)+'</span></small>' : '';
                const partial = existing.length > 0 && existing.length < bundle.length;
                return '<label class="perm-line"><input type="checkbox" name="member" value="'+id+'" ' +
                    (partial ? 'data-partial ' : existing.length ? 'checked ' : '') + disabled('data') + '>' +
                    '<span translate="no">'+escapeHtml(name)+'</span>' + (partial ? '<small>Acceso parcial anterior</small>' : '') + badge + '</label>';
            });
            const leadLock = disabled('data') || disabled('manage');
            const leadOption = check('group_lead',smsText(
                'Líder de grupo · Puede restablecer contraseñas de los miembros seleccionados',
                '组长 · 可重置下方已分配员工的登录密码'),data.group_lead,leadLock);
            const releaseNotice = data.group_lead ? '<p role="alert" data-release hidden>'+(smsText(
                'Al guardar, la cuenta pasará a Data Agent sin miembros y se desvincularán sus cuentas de los empleados. Perderá el acceso a sus informes, exportaciones y restablecimiento de contraseñas.',
                '保存后将转为普通 Data Agent，解除全部工作账户与员工工号的绑定，并撤销相关查看、导出和重置密码权限。如需只读访问，请另行分配。'))+'</p>' : '';
            tab('Datos',leadOption+releaseNotice+'<div data-roster><p data-exclusive hidden>'+smsText(
                'Cada cuenta solo puede tener un líder. Al retirarla y guardar, también se desvincula del empleado y se cierra la solicitud pendiente.',
                '每个工作账户只能归属一个组长。取消勾选并保存会自动解绑对应员工工号，并关闭该账户的待审批申请。')+
                '</p><p role="alert" data-conflict hidden>'+smsText('Hay miembros seleccionados con otro líder.',
                '已选员工中有人归属其他组长，请取消冲突项或先解绑。')+'</p><p>Seleccione agentes para consultar SMS y correos con destinatario y contenido, llamadas locales y grabaciones. ' +
                (bundle.includes('read_export') ? 'Incluye exportación de informes sin destinatarios ni mensajes.' : 'Exportación bloqueada por el equipo.') +
                '</p><input class="form-control" type="search" placeholder="Buscar agente">' +
                '<button type="button" class="btn btn-secondary btn-sm" data-all="1" '+disabled('data')+'>Seleccionar visibles</button> ' +
                '<button type="button" class="btn btn-secondary btn-sm" data-all="0" '+disabled('data')+'>Deseleccionar visibles</button>' +
                '<div class="perm-scroll">'+rows.join('')+'</div></div>',disabled('data') || (data.group_lead && leadLock) ? null : form => {
                    const release = data.group_lead && !form.elements.group_lead.checked;
                    const rights = release ? [] : [...form.querySelectorAll('[name=member]')].flatMap(box => {
                        if (box.indeterminate) return data.rights.filter(([k,id]) => id===box.value && bundle.includes(k));
                        return box.checked ? bundle.map(key => [key,box.value]) : [];
                    });
                    return api('/api/access/'+uid,{method:'PUT',body:{team,rights,group_lead:form.elements.group_lead.checked,previous:data.rights}});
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
                (item.save ? '<button type="submit" class="btn btn-primary">'+(item.title==='签到监控'?'保存签到监控':'Guardar '+item.title)+'</button>' : '') + '</div></form>';
            const form = area.querySelector('form');
            const pool = form.querySelector('[data-pool]');
            if (pool) trainingList(pool, data.pool_members, data.pool_ids, data.other_leads);
            function syncExtras() {
                if (training && item.title === 'Datos') {
                    form.elements.read_export.disabled = !form.elements.group_lead.checked ||
                        form.elements.group_lead.disabled || !data.bundle.includes('read_export');
                } else if (analyst && item.title === 'Datos') {
                    const exclusive = form.elements.group_lead.checked;
                    const notice = form.querySelector('[data-release]');
                    if (notice) {
                        notice.hidden = exclusive;
                        form.querySelector('[data-roster]').hidden = !exclusive;
                    }
                    let conflict = false;
                    form.querySelector('[data-exclusive]').hidden = !exclusive;
                    for (const badge of form.querySelectorAll('[data-owner]')) {
                        const box = badge.parentElement.querySelector('input');
                        const selected = box.checked || box.indeterminate;
                        badge.hidden = !exclusive;
                        // An existing Data Agent selection must be explicitly removed, never silently dropped.
                        box.disabled = !!disabled('data') || (exclusive && !selected);
                        if (exclusive && selected) conflict = true;
                    }
                    form.querySelector('[data-conflict]').hidden = !conflict;
                    const submit = form.querySelector('[type=submit]');
                    if (submit) submit.disabled = conflict;
                }
                if (leader && item.title === 'Servicios') {
                    const fields = form.elements;
                    for (const cell of form.querySelectorAll('[data-cap]')) {
                        const cc = cell.dataset.cap;
                        const limit = dailyCap({
                            sms_countries: fields['sms_'+cc].checked ? [cc] : [],
                            sms_cap: Number(fields.sms_cap.value),
                            ['sms_cap_'+cc]: Number(fields['sms_cap_'+cc].value)
                        }, cc);
                        cell.textContent = limit === null ? '—' : limit || 'Sin límite diario';
                        cell.style.color = limit === 0 ? '#b42318' : '';
                        cell.style.fontWeight = limit === 0 ? '700' : '';
                    }
                }
                if (leader && item.title === 'Gestión') {
                    const voice = form.elements.voice;
                    voice.disabled = !!disabled('voice') || !form.elements.manage.checked;
                    if (!form.elements.manage.checked) voice.checked = false;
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
                if (['checkbox','number'].includes(e.target.type)) refresh();
                if (e.target.type === 'search') {
                    if (pool) return; // trainingList already filtered the shared account list.
                    const term = e.target.value.trim().toLowerCase();
                    for (const box of form.querySelectorAll('[name=member]')) {
                        const label = box.parentElement;
                        label.style.display = label.querySelector('span').textContent.toLowerCase().includes(term) ? '' : 'none';
                    }
                } else form.dataset.dirty = 1;
            };
            form.querySelectorAll('[data-all]').forEach(b=>b.onclick=()=>{
                for (const box of form.querySelectorAll('input[type=checkbox]:enabled')) {
                    if (box.name === 'group_lead' || box.parentElement.style.display === 'none') continue;
                    if (b.dataset.all==='1' && form.elements.group_lead?.checked &&
                        box.parentElement.querySelector('[data-owner]')) continue;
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
            b.onclick = ()=>{ if (!area.querySelector('form').dataset.dirty || panelConfirm('¿Descartar cambios sin guardar?')) draw(i); };
            panel.querySelector('nav').append(b);
        });
        draw(0);
    } catch (err) { showToast(err.message,'error'); }
}

function agentRollup(rows) {
    const totals = {};
    for (const row of rows) {
        for (const key of ['calls','answered','seconds','sms','mail','promises']) {
            if (row[key] != null) totals[key] = (totals[key] || 0) + row[key];
        }
    }
    if (totals.calls != null) totals.rate = totals.calls ? 100 * totals.answered / totals.calls : 0;
    return totals;
}

// One timer per mounted report. A follow-up read must not start another GetBill job.
const reportIntervals = new WeakMap();
function watchReport(host, key, result, reload, dirty = () => false) {
    const viewer = state.user;
    if (!viewer || !host.isConnected) return;
    const previous = host.querySelector('[data-report-updates]');
    previous?.remove();
    const bar = document.createElement('div');
    bar.dataset.reportUpdates = key;
    bar.className = 'filter-row mb-3';
    const label = document.createElement('label'), select = document.createElement('select');
    label.textContent = 'Actualización automática ';
    select.className = 'form-control';
    select.style.width = 'auto';
    for (const min of [0,1,5]) select.add(new Option(min ? min+' min' : 'Desactivada', min));
    const intervals = reportIntervals.get(viewer) || {};
    reportIntervals.set(viewer,intervals);
    select.value = intervals[key] || '0';
    label.append(select);
    const manual = document.createElement('button');
    manual.type = 'button';
    manual.className = 'btn btn-secondary btn-sm';
    manual.textContent = 'Actualizar ahora';
    const status = document.createElement('span');
    status.setAttribute('role','status');
    const clock = value => new Date(value).toLocaleTimeString('es-VE',{
        timeZone:'America/Caracas',hourCycle:'h23',hour:'2-digit',minute:'2-digit',second:'2-digit'});
    const notices = {
        running:'Sincronizando llamadas…',
        partial:'Sincronización parcial. Revise la cobertura.',
        unavailable:'Sincronización no disponible. Revise la cobertura.'
    };
    const time = document.createElement('time');
    time.textContent = clock(result.readTime || Date.now())+' VE';
    status.append('Hora de consulta ',time);
    if (result.syncFinished) {
        const finished = document.createElement('time');
        finished.textContent = clock(result.syncFinished)+' VE';
        const caption = document.createElement('span');
        caption.textContent = 'Último intento de sincronización';
        status.append(' · ',caption,' ',finished);
    }
    if (notices[result.syncState]) {
        const note = document.createElement('strong');
        note.textContent = notices[result.syncState];
        status.append(' · ',note);
    }
    bar.append(label,manual,status);
    host.prepend(bar);
    host.pendingReads = result.syncState === 'running' ? (host.pendingReads || 0)+1 : 0;
    let timer;
    const active = () => bar.isConnected && state.user === viewer;
    function schedule() {
        clearTimeout(timer);
        const checking = result.syncState === 'running';
        const delay = checking ? Math.min(30000,5000 * (host.pendingReads || 1)) : Number(select.value)*60000;
        if (!delay) return;
        timer = setTimeout(() => {
            if (!active()) return;
            if (document.hidden || dirty() || host.querySelector('dialog[open],details[open]') ||
                host.querySelector('input:focus,select:focus:not([data-report-updates] select)')) return schedule();
            reload(checking ? 'check' : 'start', true);
        },delay);
    }
    select.onchange=()=>{ intervals[key]=select.value; schedule(); };
    manual.onclick=()=>{ if (active()) { clearTimeout(timer); reload('start'); } };
    schedule();
}

// Shared by the quality report and the lead overview. All values are text nodes.
async function renderDesktopStats(parent, day, team) {
    parent.querySelector('[data-desktop-stats]')?.remove();
    const panel = document.createElement('div');
    panel.dataset.desktopStats = '';
    panel.className = 'card mb-4';
    parent.append(panel);
    const viewer = state.user;
    const active = () => panel.isConnected && viewer === state.user;
    function add(parent, tag, value, className) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (value != null) node.textContent = String(value);
        parent.append(node);
        return node;
    }
    function table(target, headings, rows, fields, select) {
        if (!rows.length) {
            add(target,'p',smsText('Sin datos','暂无数据'),'empty-state');
            return;
        }
        const grid = add(add(target,'div',null,'table-container'),'table');
        const head = add(add(grid,'thead'),'tr');
        for (const label of headings) add(head,'th',label);
        const body = add(grid,'tbody');
        for (const row of rows) {
            const tr = add(body,'tr');
            for (const value of fields(row)) add(tr,'td',value ?? '—');
            if (select) {
                const button = add(add(tr,'td'),'button',smsText('Sitios','站点'),'btn btn-secondary btn-sm');
                button.type = 'button';
                button.onclick = () => select(row);
            }
        }
    }
    const args = new URLSearchParams();
    if (day) args.set('date',day);
    if (team) args.set('team_id',team);
    const url = '/api/work/desktop-stats?';
    const header = add(panel,'div',null,'card-header card-header-wrap');
    add(header,'h3',smsText('Actividad del navegador de trabajo','专用浏览器活跃统计'));
    const status = add(header,'span','…','text-secondary');
    const list = add(panel,'div');
    const detail = add(panel,'div');
    let sequence = 0;
    async function drill(person) {
        const ticket = ++sequence;
        detail.replaceChildren();
        const line = add(detail,'div',null,'card-header');
        add(line,'strong',person.staff_number+' · '+person.full_name);
        add(line,'button',smsText('Cerrar','关闭'),'btn btn-ghost btn-sm').onclick = () => {
            ++sequence;
            detail.replaceChildren();
        };
        try {
            const query = new URLSearchParams(args);
            query.set('profile_id',person.profile_id);
            const data = await api(url+query);
            if (!active() || ticket !== sequence) return;
            table(detail, smsText('Sitio|Visitas|Estancia (s)|Activo (s)|Primera (VE)|Última (VE)',
                '站点|访问次数|停留秒数|活跃秒数|首次 (VE)|末次 (VE)').split('|'), data.sites,
                s => [s.host+s.path_group,s.visit_count,s.stay_sec,s.active_sec,s.first_seen_ve,s.last_seen_ve]);
        } catch (error) {
            if (active() && ticket === sequence) add(detail,'p',error.message);
        }
    }
    try {
        const data = await api(url+args);
        if (!active()) return;
        args.set('date',data.date);
        status.textContent = data.date+' · Venezuela';
        table(list, smsText('Código|Nombre|Estado|Foco|Activo|Inactivo|Sin foco|Máx. inactivo|5 min|10 min|Versión|Detalle',
            '工号|姓名|在线状态|聚焦状态|活跃|静默|失焦|最长静默|5 分钟次数|10 分钟次数|版本|详情').split('|'),
            data.rows, r => [r.staff_number,r.full_name,
                r.online_state==='online'?smsText('En línea','在线'):smsText('Desconectado','离线'),
                r.focused_state==='focused'?smsText('Sí','聚焦'):r.focused_state==='unfocused'?smsText('No','失焦'):'—',
                ...[r.active_sec,r.idle_sec,r.unfocused_sec,r.max_idle_sec].map(v=>voiceCdrClock(v)),
                r.idle_5m_count,r.idle_10m_count,r.app_version], drill);
    } catch (error) {
        if (active()) status.textContent = error.message;
    }
}

async function renderAgentReport(container) {
    const viewer = state.user;
    const analyst = ['data_agent','trainer'].includes(viewer.role);
    const scopeLabel = viewer.role === 'trainer' ? smsText('Capacitación · Cuentas asignadas · Hora de Venezuela','培训 · 已分配账户 · 委内瑞拉时间') : viewer.group_lead ? 'Líder de grupo · Cuentas asignadas · Hora de Venezuela' : analyst ? 'Solo lectura · Hora de Venezuela · Solo cuentas asignadas' :
        viewer.role === 'admin' ? 'Hora de Venezuela · Todos los equipos activos' : 'Hora de Venezuela · Mi equipo';
    const active = () => form.isConnected && state.user === viewer;
    const esc = v => escapeHtml(String(v ?? '—'));
    const cols = {
        name:'Cuenta',staff_number:'Empleado vinculado',team:'Equipo',presence:'Estado actual',
        warnings:'Alertas de inactividad',
        idle_notices:'Avisos de 3 min',
        idle_warnings:'Alertas de 10 min',
        idle_intervals:'Intervalos de 3 min',
        idle_seconds:'Inactividad acumulada',
        logouts:'Salidas voluntarias',
        drops:'Desconexiones',offline:'Tiempo sin conexión',lead_name:'Líder asignado',country:'País',extensions:'Extensiones',calls:'Llamadas',
        answered:'Conectadas',missed:'Sin conexión',rate:'Conexión',seconds:'Duración',
        sms:'SMS',sms_ok:'SMS enviados',sms_failed:'SMS fallidos',segments:'Segmentos',
        mail:'Correos',mail_ok:'Correos enviados',mail_failed:'Correos fallidos',promises:'Promesas',unique_calls:'Destinos únicos',
        average:'Promedio',long_calls:'Más de 30 s',recordings:'Grabaciones',unique_sms:'Números SMS únicos',
        first:'Primera llamada',last:'Última llamada'
    };
    const shortTitles = {
        presence:'Estado', warnings:'Alertas inact.', idle_notices:'Avisos 3m',
        idle_warnings:'Alertas 10m', idle_intervals:'Tramos 3m', idle_seconds:'Tiempo inact.',
        logouts:'Salidas', offline:'Tiempo offline', unique_sms:'SMS únicos', unique_calls:'Dest. únicos'
    };
    const format = (k,v) => v == null || v === '' ? '—' : k==='rate' ? v.toFixed(2)+'%' :
        k==='presence'?({online:'En línea',off:'Fuera de turno',
        break:'Almuerzo',stale:'Sin señal',lost:'Desconectado',
        logout:'Sesión cerrada'})[v] :
        ['seconds','average','offline','idle_seconds'].includes(k) ? voiceCdrClock(v) : esc(v);
    container.innerHTML = `<div class="agent-overview">
        <h1>Resumen de agentes</h1><p>${scopeLabel}</p>
        ${viewer.group_lead && window.StaffUI ? StaffUI.button() : ""}
        ${viewer.role==='trainer'?'<button class="btn btn-secondary" data-training-passwords>Cambiar contraseñas</button>':''}
        <form class="card"><label>Desde<input type="date" name="start" required></label>
        <label>Hasta<input type="date" name="end" required></label>
        ${viewer.role === 'admin' ? '<label>Equipo<select name="team"><option value="">Todos</option></select></label>' : ''}
        <label>Líder asignado<select name="lead"><option value="">Todos</option><option value="-">Sin asignar</option></select></label>
        <label>País de cuenta<select name="country"><option value="">Todos</option></select></label>
        <label>Buscar cuenta<input name="query" type="search" placeholder="Cuenta o empleado"></label>
        <details class="agent-picker"><summary>Miembros</summary><div></div></details>
        <details class="agent-picker" data-columns><summary>Columnas</summary><div>
            <button type="button" data-show-all>Mostrar todas</button>
        </div></details>
        <button class="btn btn-primary">Consultar</button>
        <button type="button" class="btn btn-secondary" data-reset>Restablecer</button>
        <button type="button" class="btn btn-secondary" data-export disabled>Excel</button>
        ${viewer.group_lead && analyst ? '<button type="button" class="btn btn-secondary" data-export-promises disabled>Promesas (.xlsx)</button>' : ''}</form>
        <section aria-live="polite"></section><dialog></dialog></div>`;
    const form = container.querySelector('form'), {start,end,country,query,team,lead} = form.elements;
    const output = container.querySelector('section'), modal = container.querySelector('dialog');
    const picker = form.querySelector('details'), excel = form.querySelector('[data-export]');
    const promises = form.querySelector('[data-export-promises]');
    let loading = true, downloading = false;
    function updatePromises() {
        if (promises) promises.disabled = loading || downloading || !data || !visible.length ||
            !visible.every(r => r.export && r.can_reset);
    }
    if (promises) promises.onclick = async () => {
        if (!active() || promises.disabled) return;
        const args = new URLSearchParams({kind: 'promises', export: 1});
        visible.forEach(r => args.append('member', r.id));
        downloading = true;
        updatePromises();
        try { await downloadCsvExport('/api/agent/report?' + args, 'promesas.xlsx'); }
        catch (err) { showToast(err.message, 'error'); }
        finally { downloading = false; updatePromises(); }
    };
    let data, visible=[], sequence=0, sort='name', sign=1;
    const bulk = container.querySelector('[data-training-passwords]');
    if (bulk) bulk.onclick = () => trainingPasswords(container,data?.rows.filter(r=>r.can_reset) || []);
    const hidden = new Set();
    const defaultHidden = new Set(['team']);
    const hiddenColumns = new Set(defaultHidden);
    const columnPicker = form.querySelector('[data-columns] div');
    const storageKey = viewer.id == null ? null : `agent-overview-hidden-cols:v2:${viewer.id}`;
    if (storageKey) {
        try {
            const saved = JSON.parse(localStorage.getItem(storageKey));
            if (Array.isArray(saved)) {
                hiddenColumns.clear();
                for (const key of Object.keys(cols)) {
                    if (key !== 'name' && saved.includes(key)) hiddenColumns.add(key);
                }
            }
        } catch { /* Unavailable storage or invalid JSON: retain defaults. */ }
    }
    function updateColumns() {
        if (storageKey) {
            try {
                localStorage.setItem(storageKey, JSON.stringify([...hiddenColumns]));
            } catch { /* Keep the current selection in memory. */ }
        }
        draw();
    }
    columnPicker.querySelector('[data-show-all]').onclick = () => {
        hiddenColumns.clear();
        for (const check of columnPicker.querySelectorAll('input')) check.checked = true;
        updateColumns();
    };
    const ascendingFirst = new Set(['name','staff_number','team','lead_name','country','extensions','first','last']);
    const collator = new Intl.Collator('es',{numeric:true});
    function compareRows(a,b) {
        const x=a[sort], y=b[sort];
        const emptyX=x==null || x==='', emptyY=y==null || y==='';
        if (emptyX !== emptyY) return emptyX ? 1 : -1;
        const order = emptyX ? 0 : typeof x==='number' && typeof y==='number' ?
            x-y : collator.compare(x,y);
        return sign*order || collator.compare(a.name,b.name) || a.id-b.id;
    }
    for (const [key,title] of Object.entries(cols)) {
        if (key==='name') continue;
        const label=document.createElement('label'), check=document.createElement('input');
        check.type='checkbox'; check.checked=!hiddenColumns.has(key);
        check.onchange=()=>{
            if (check.checked) hiddenColumns.delete(key);
            else {
                hiddenColumns.add(key);
                if (sort===key) { sort='name'; sign=1; }
            }
            updateColumns();
        };
        label.append(check,title); columnPicker.append(label);
    }
    start.value = end.value = todayLocalStr();
    let pinned = false;
    const preset=new URLSearchParams(location.hash.split('?')[1]||'');
    const ids=new Set((preset.get('accounts')||'').split(',').filter(id=>/^[1-9][0-9]*$/.test(id)));
    const seen=new Set();
    let initialTeam=team?preset.get('team'):'';
    const clearScope=()=>{
        ids.clear(); hidden.clear(); initialTeam='';
        if(team) team.value='';
        container.querySelector('[data-scope]')?.remove();
        history.replaceState(history.state,'','#/agent-report');
    };
    if(ids.size){
        start.value=preset.get('start')||start.value;
        end.value=preset.get('end')||end.value;
        pinned=!!(start.value&&end.value&&start.value<=end.value);
        if(!pinned) start.value=end.value=todayLocalStr();
        form.insertAdjacentHTML('beforebegin',`<p class="card" data-scope><strong>Historial de actividad</strong> <span class="text-danger" data-no-match hidden>Sin cuentas activas coincidentes</span>
            <span translate="no">${esc(preset.get('staff')||'')}</span>
            <button type="button" class="btn btn-secondary">Mostrar todos</button></p>`);
        container.querySelector('[data-scope] button').onclick=()=>{
            clearScope(); lead.value=query.value=country.value='';
            if(data){refreshLeads();filterMembers();}
        };
    }
    start.oninput = end.oninput = () => { pinned = true; };
    function refreshLeads() {
        if (!data) return;
        const previous = lead.value;
        lead.length = 2;
        const scoped = data.rows.filter(r=>!team?.value || r.team===team.value);
        for (const name of [...new Set(scoped.map(r=>r.lead_name).filter(Boolean))].sort(collator.compare)) {
            const option = new Option(name,'@'+name);
            option.setAttribute('translate','no');
            lead.add(option);
        }
        lead.value = previous;
        if (!lead.value) lead.value = '';
    }
    function matches(r) {
        return (!team?.value || team.value===r.team) && (!country.value || country.value===r.country)
            && (!lead.value || lead.value===(r.lead_name ? '@'+r.lead_name : '-'))
            && [r.name, r.staff_number || ''].some(v=>v.toLowerCase().includes(query.value.trim().toLowerCase()));
    }
    function rebuildPicker() {
        if (!data) return;
        const candidates=data.rows.filter(matches);
        const list=picker.querySelector('div');
        list.innerHTML='<button type="button">Todos</button> <button type="button">Ninguno</button>';
        for (const r of candidates) {
            const item=document.createElement('label'), check=document.createElement('input');
            check.type='checkbox'; check.checked=!hidden.has(r.id);
            check.onchange=()=>{ if(check.checked) hidden.delete(r.id); else hidden.add(r.id); draw(); };
            item.append(check,r.name); list.append(item);
        }
        list.querySelectorAll('button').forEach((b,i)=>b.onclick=()=>{
            candidates.forEach(r=>i ? hidden.add(r.id) : hidden.delete(r.id));
            list.querySelectorAll('input').forEach(c=>c.checked=!i); draw();
        });
    }
    function draw() {
        if (!data) return;
        visible = data.rows.filter(r => !hidden.has(r.id) && matches(r));
        visible.sort(compareRows);
        excel.disabled = !visible.length || !visible.every(r=>r.export);
        updatePromises();
        const total = agentRollup(visible);
        const cards = {members:'Miembros',calls:'Llamadas',answered:'Conectadas',rate:'Conexión',
            seconds:'Duración',sms:'SMS',mail:'Correos',promises:'Promesas'};
        if (visible.some(r=>r.warnings!=null)) {
            cards.warnings=cols.warnings;
            total.warnings=visible.reduce((n,r)=>n+(r.warnings||0),0);
        }
        total.members = visible.length;
        const keys = Object.keys(cols).filter(key=>!hiddenColumns.has(key));
        output.innerHTML = '<div class="agent-totals">'+Object.entries(cards).map(([k,label])=>
            '<div class="card">'+label+'<strong>'+format(k,total[k])+'</strong></div>').join('')+'</div>'+
            '<p>'+esc(data.start)+' → '+esc(data.end)+' · Cobertura de llamadas (VE) · '+
            (data.coverage.map(esc).join(' / ') || 'Sin cobertura confirmada')+'</p>'+
            (visible.some(r=>r.idle_intervals!=null) ? '<p>Solo intervalos completos verificados. Las alertas de inactividad incluyen las históricas y las de 10 min.</p>' : '')+
            (visible.length ? '<div class="card agent-grid"><table><thead><tr>'+keys.map(k=>
                '<th aria-sort="'+(sort===k?(sign>0?'ascending':'descending'):'none')+'">'+
                '<button type="button" data-sort="'+k+'" title="'+cols[k]+'"><span>'+(shortTitles[k] || cols[k])+'</span></button></th>').join('')+
            '</tr></thead><tbody>'+visible.map((r,i)=>'<tr>'+keys.map(k=>{
                const value = format(k,r[k]);
                if (k==='warnings' && analyst && viewer.work_inbox===true && r.warnings>0)
                    return '<td><button type="button" data-warning="'+r.id+'">'+value+'</button></td>';
                if (k==='presence') return '<td data-ui>'+value+'</td>';
                if (k==='lead_name' || k==='staff_number') return '<td translate="no">'+value+'</td>';
                if (k==='name' && analyst && r.can_reset) return '<td>'+value+
                    ' <button type="button" data-lead-reset="'+i+'">Restablecer contraseña</button></td>';
                const clickable = analyst && r[k]>0 && ['calls','answered','missed','sms','sms_ok','sms_failed','mail','mail_ok','mail_failed'].includes(k);
                return '<td>'+(clickable ? '<button data-row="'+i+'" data-field="'+k+'">'+value+'</button>' : value)+'</td>';
            }).join('')+'</tr>').join('')+'</tbody></table></div>' :
            '<p>'+(data.rows.length?'Sin coincidencias':'No hay miembros asignados.')+'</p>');
        output.querySelectorAll('[data-warning]').forEach(b=>b.onclick=()=>WorkWatch.details(b.dataset.warning,data.start,data.end));
        output.querySelectorAll('[data-lead-reset]').forEach(b=>b.onclick=()=>resetPassword(visible[b.dataset.leadReset]));
        output.querySelectorAll('[data-sort]').forEach(b=>b.onclick=()=>{
            const key=b.dataset.sort;
            sign = sort===key ? -sign : ascendingFirst.has(key) ? 1 : -1;
            sort=key;
            const left=output.querySelector('.agent-grid').scrollLeft;
            draw();
            output.querySelector('.agent-grid').scrollLeft=left;
            output.querySelector('[data-sort="'+key+'"]').focus({preventScroll:true});
        });
        output.querySelectorAll('[data-row]').forEach(b=>b.onclick=()=>detail(visible[b.dataset.row],b.dataset.field));
    }
    function resetPassword(row) {
        const dialog = document.createElement('dialog');
        dialog.innerHTML = `<form method="dialog">
            <strong translate="no">${esc(row.name)}</strong>
            <p>Se cerrará la sesión de esta cuenta.</p>
            <label>Nueva contraseña (6–128 caracteres)
                <input class="form-control" type="password" name="first" autocomplete="new-password" required minlength="6" maxlength="128"></label>
            <label>Confirmar contraseña
                <input class="form-control" type="password" name="again" autocomplete="new-password" required minlength="6" maxlength="128"></label>
            <p role="alert"></p>
            <button type="button" class="btn btn-secondary">Cancelar</button>
            <button type="submit" class="btn btn-primary">Restablecer contraseña</button>
        </form>`;
        container.querySelector('.agent-overview').append(dialog);
        const editor = dialog.querySelector('form'), error = editor.querySelector('[role=alert]');
        const submit = editor.querySelector('[type=submit]');
        dialog.onclose = () => dialog.remove();
        editor.querySelector('[type=button]').onclick = () => dialog.close();
        editor.onsubmit = async e => {
            e.preventDefault();
            if (!active() || submit.disabled) return;
            const password = editor.elements.first.value;
            if (password !== editor.elements.again.value || password.trim() !== password) {
                error.textContent = 'Compruebe ambas contraseñas y quite los espacios al inicio y al final.';
                return;
            }
            submit.disabled = true;
            try {
                await api('/api/agent/members/'+row.id+'/password',{method:'POST',body:{password}});
                dialog.close();
                showToast('Contraseña actualizada','success');
            } catch (err) { error.textContent=err.message; submit.disabled=false; }
        };
        dialog.showModal();
    }
    function detail(row,key) {
        const kind = key.split('_')[0], voice = ['calls','answered','missed'].includes(kind);
        const range = data;
        modal.innerHTML = '<form method="dialog"><strong><span translate="no">'+esc(row.name)+'</span> · <span>'+cols[key]+'</span></strong>'+
            '<button class="btn btn-secondary">Cerrar</button></form><p>'+esc(range.start)+' → '+esc(range.end)+' VE</p>'+
            (voice?'<label>País de llamada <select></select></label>':'')+'<article></article>';
        const select = modal.querySelector('select'), area = modal.querySelector('article');
        if (voice) {
            for (const cc of row.routes) select.add(new Option(cc.toUpperCase(),cc));
            select.onchange=()=>loadPage(1);
        }
        modal.onclose=()=>{ if (!modal.open) modal.replaceChildren(); };
        if (!voice && row.export) {
            const download=document.createElement('button');
            download.type='button'; download.className='btn btn-secondary'; download.textContent='CSV';
            download.onclick=async()=>{
                const params=new URLSearchParams({kind:'read_'+kind,day:range.start,end:range.end,member:row.id,
                    status:key.endsWith('_failed')?'failed':key.endsWith('_ok')?'sent':'',export:1});
                try { await downloadCsvExport('/api/agent/report?'+params,'registros.csv'); }
                catch(err) { showToast(err.message,'error'); }
            };
            modal.querySelector('form').append(download);
        }
        modal.showModal();
        let version=0;
        async function loadPage(page) {
            const token=++version, cc=select?.value;
            area.textContent='Consultando…';
            const args = voice ? new URLSearchParams({country:cc,date_from:range.windows[cc].start,date_to:range.windows[cc].end,
                account_id:row.id,page,per_page:50,answered:key==='answered'?'si':key==='missed'?'no':''}) :
                new URLSearchParams({kind:'read_'+kind,day:range.start,end:range.end,member:row.id,page,
                    status:key.endsWith('_failed')?'failed':key.endsWith('_ok')?'sent':''});
            try {
                const res = await api((voice?'/api/agent/voice/cdr?':'/api/agent/report?')+args);
                if (!active() || !area.isConnected || version!==token) return;
                const rows=voice?res.records:res.rows;
                const labels = voice ? {inicio:'Inicio',extension:'Extensión',destinatario:'Destino',respuesta:'Respuesta',
                    espera_seg:'Espera (s)',duracion_seg:'Duración (s)',grabacion:'Audio'} :
                    {fecha:'Fecha',telefono:'Teléfono',destinatario:'Correo',asunto:'Asunto',mensaje:'Mensaje',
                     status:'Estado',segmentos:'Segmentos',reintento:'Reintento'};
                const keys=Object.keys(labels).filter(k=>rows.some(r=>k in r));
                area.innerHTML = '<p>'+res.total+' registros</p><div class="agent-grid"><table><thead><tr>'+
                    keys.map(k=>'<th>'+labels[k]+'</th>').join('')+'</tr></thead><tbody>'+
                    rows.map((r,i)=>'<tr>'+keys.map(k=>'<td>'+(k==='grabacion' && r[k] ?
                        '<button data-play="'+i+'">Reproducir</button>':esc(r[k] || (r[k]===0?0:'—')))+'</td>').join('')+'</tr>').join('')+
                    '</tbody></table></div>';
                area.querySelectorAll('[data-play]').forEach(b=>b.onclick=async()=>{
                    b.disabled = true;
                    try { await window.voiceCdrPlayRecord(rows[b.dataset.play].grabacion,cc); }
                    finally { b.disabled = false; }
                });
                for (const offset of [-1,1]) {
                    if (offset<0 ? page===1 : page*(res.per_page||50)>=res.total) continue;
                    const b=document.createElement('button');
                    b.className='btn btn-secondary'; b.textContent=offset<0?'Anterior':'Siguiente';
                    b.onclick=()=>loadPage(page+offset); area.append(b);
                }
            } catch (err) { if (version===token) area.textContent=err.message; }
        }
        loadPage(1);
    }
    async function refresh(mode='start', background=false) {
        const token=++sequence;
        loading = true;
        updatePromises();
        if (!pinned && start.value === end.value && data && data.start === start.value)
            start.value = end.value = todayLocalStr();
        if (!background) {
            container.querySelector('[data-report-updates]')?.remove();
            data=null;
            picker.querySelector('div').replaceChildren();
            excel.disabled=true;
            form.querySelectorAll('details').forEach(d=>d.open=false);
            output.textContent='Consultando…';
        }
        const args=new URLSearchParams({kind:'overview',day:start.value,end:end.value});
        try {
            const next=await api('/api/agent/report?'+args,{headers:{'X-Report-Refresh':mode}});
            if (!active() || token!==sequence) return;
            const oldGrid = output.querySelector('.agent-grid');
            const left = oldGrid?.scrollLeft || 0, top = oldGrid?.scrollTop || 0;
            data=next;
            const notice=container.querySelector('[data-scope] [data-no-match]');
            if(notice)notice.hidden=!ids.size||data.rows.some(row=>ids.has(String(row.id)));
            if(ids.size) for(const row of data.rows){
                if(!seen.has(row.id)&&!ids.has(String(row.id))) hidden.add(row.id);
                seen.add(row.id);
            }
            const previous=country.value;
            country.length=1;
            for (const cc of new Set(data.rows.map(r=>r.country).filter(Boolean))) country.add(new Option(cc,cc));
            country.value=previous; if (!country.value) country.value='';
            if (team) {
                const current=initialTeam||team.value;
                initialTeam='';
                team.length=1;
                for (const name of new Set(data.rows.map(r=>r.team).sort())) {
                    const option=new Option(name,name);
                    option.setAttribute('translate','no');
                    team.add(option);
                }
                team.value=current;
                if (!team.value) team.value='';
            }
            refreshLeads();
            loading = false;
            rebuildPicker();
            draw();
            if (viewer.role === 'data_agent' && viewer.group_lead) renderDesktopStats(form.parentElement, data.end);
            const grid = output.querySelector('.agent-grid');
            if (grid) { grid.scrollLeft = left; grid.scrollTop = top; }
            watchReport(form.parentElement,'overview',data,refresh,
                () => start.value !== data.start || end.value !== data.end);
        } catch(err) {
            if (!active() || token!==sequence) return;
            data=null;
            picker.querySelector('div').replaceChildren();
            excel.disabled=true;
            updatePromises();
            output.textContent=err.message;
            container.querySelector('[data-report-updates]')?.remove();
        }
    }
    form.onsubmit=e=>{e.preventDefault();refresh();};
    function filterMembers() { rebuildPicker(); draw(); }
    lead.onchange=country.onchange=query.oninput=filterMembers;
    if (team) team.onchange=()=>{ lead.value=''; refreshLeads(); filterMembers(); };
    form.querySelector('[data-reset]').onclick=()=>{
        clearScope(); pinned=false; sort='name'; sign=1; hidden.clear(); if (team) team.value=''; query.value=country.value=lead.value=''; start.value=end.value=todayLocalStr();refresh();
    };
    excel.onclick=async()=>{
        const args=new URLSearchParams({kind:'overview',export:1,day:data.start,end:data.end});
        visible.forEach(r=>args.append('member',r.id));
        try { await downloadCsvExport('/api/agent/report?'+args,'resumen.xlsx'); }
        catch (err) { showToast(err.message,'error'); }
    };
    await refresh();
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
    let applied;
    async function load(page = 1, paging = false) {
        const request = ++sequence;
        if (!paging) applied = {view, date_from:start.value, date_to:end.value, q:q.value};
        const args = new URLSearchParams({...applied, page});
        output.textContent = 'Consultando…';
        try {
            const data = await api('/api/admin/operations?' + args);
            if (request !== sequence || viewer !== state.user || !output.isConnected) return;
            let rows = data.rows, columns, note, cells;
            if (view === 'staff') {
                const search = applied.q.trim().toLowerCase();
                rows = rows.filter(r => (r.username+' '+r.team).toLowerCase().includes(search));
                columns = ['','Equipo','Miembro','Telefonía','Extensión','SMS','Canal SMS','Tope país','Tope total','Correo','Límite adicional de correos',''];
                note = 'Configuración actual · Límites diarios por miembro. Se aplican ambos topes de SMS.';
                cells = r => [r.is_active ? '<input type="checkbox" aria-label="Seleccionar cuenta '+r.id+'" data-member="'+r.id+'">' : '',text(r.team),text(r.username)+(r.is_active ? '' : ' · Inactivo'),route(r,'voice'),text(r.extnumber || '—'),
                    route(r,'sms'),text(r.channel || 'Sin canal'),cap(r.country_cap),cap(r.total_cap),r.mail ? 'Permitido' : 'Bloqueado',cap(r.mail_limit),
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
                    button.onclick = () => load(page+offset, true);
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
        '<option value="mail_limit">Límite correo adicional</option></select>' +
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
        if (!panelConfirm(targets[0].team + ' · ' + targets.length + ' miembros\n' + names + '\n' +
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

// Both management pages share the same editor and snapshot semantics.
async function trainingPoolEntry(anchor) {
    const user = state.user;
    if (!anchor || anchor.parentElement.querySelector('[data-training-pool]')) return;
    if (user.role !== 'admin' && !(user.role==='team_admin' && user.training_access && user.permissions.includes('users'))) return;
    const button = document.createElement('button');
    button.className = 'btn btn-secondary btn-sm';
    button.dataset.trainingPool = '';
    button.hidden = true;
    anchor.before(button);
    try {
        const teams = user.role==='admin' ? (await api('/api/teams')).teams.filter(t=>t.training_access) : [user];
        if (!teams.length || user!==state.user || !button.isConnected) return;
        button.textContent = window.panelText('Cuentas de capacitación');
        button.hidden = false;
        button.onclick = () => trainingAccounts(teams);
    } catch (err) { showToast(err.message,'error'); }
}

function trainingDialog(parent, title) {
    const box = document.createElement('dialog');
    box.className = 'hire';
    box.style.width = 'min(580px,95vw)';
    box.innerHTML = `<div class="flex-between"><h2>${title}</h2>
        <button type="button" class="btn btn-secondary" data-close>Cerrar</button></div>
        <p role="alert"></p><form></form>`;
    parent.append(box);
    const close = box.querySelector('[data-close]');
    close.onclick = () => box.close();
    box.oncancel = e => { if (close.disabled) e.preventDefault(); };
    box.onclose = () => box.remove();
    box.showModal();
    return {box, close, form:box.querySelector('form'), error:box.querySelector('[role=alert]')};
}

function trainingList(form, rows, selected=[], occupied={}) {
    form.insertAdjacentHTML('afterbegin',`<input class="form-control" type="search" placeholder="Buscar agente">
        <div class="perm-scroll">${rows.map(r=>`<label class="perm-line">
        <input type="checkbox" name="account" value="${r.id}" ${selected.includes(r.id)?'checked':''}
        ${occupied[r.id]?'disabled':''}><span translate="no">${escapeHtml(r.username || r.name)}</span>
        ${occupied[r.id]?'<small translate="no"> · '+escapeHtml(occupied[r.id])+'</small>':''}</label>`).join('')}</div>`);
    form.querySelector('[type=search]').oninput = e => {
        const q = e.target.value.trim().toLowerCase();
        form.querySelectorAll('label.perm-line').forEach(row => {
            row.style.display = row.textContent.toLowerCase().includes(q) ? '' : 'none';
        });
    };
    return () => selectedAccounts(form);
}

function selectedAccounts(form) {
    return Array.from(form.querySelectorAll('[name=account]:checked'), b => Number(b.value));
}

function confirmPoolRemoval(previous, ids) {
    return previous.every(i => ids.includes(i)) ||
        panelConfirm('Se desvincularán las cuentas retiradas de los alumnos en capacitación. ¿Continuar?');
}

function saveTrainerPermissions(uid, data, form) {
    const body = {team:data.team, previous:data.rights, group_lead:form.elements.group_lead.checked,
        read_export:form.elements.read_export.checked};
    if (data.pool_enabled) {
        body.pool_previous = data.pool_ids;
        body.account_ids = selectedAccounts(form);
        if (!confirmPoolRemoval(body.pool_previous, body.account_ids)) return false;
    }
    return api('/api/access/'+uid, {method:'PUT', body});
}

function trainingAccounts(teams) {
    const {box,close,form,error} = trainingDialog(document.querySelector('#page-content'),'Cuentas de capacitación');
    const select = document.createElement('select');
    select.className = 'form-control';
    teams.forEach(t=>select.add(new Option(t.label||t.username,t.id)));
    form.before(select);
    const path = '/api/training-accounts';
    async function load() {
        select.disabled = true;
        form.replaceChildren();
        error.textContent = '';
        try {
            const team = Number(select.value);
            const snapshot = await api(path+'?team='+team);
            form.innerHTML = '<button class="btn btn-primary" type="submit">Guardar</button>';
            const selected = trainingList(form,snapshot.members,snapshot.account_ids,snapshot.other_leads);
            form.onsubmit = async e => {
                e.preventDefault();
                if (close.disabled) return;
                const account_ids = selected();
                if (!confirmPoolRemoval(snapshot.account_ids, account_ids)) return;
                select.disabled = close.disabled = true;
                try {
                    await api(path,{method:'PUT',body:{team,account_ids,previous:snapshot.previous}});
                    showToast(window.panelText('Guardado'),'success');
                    await load();
                } catch (err) { error.textContent = err.message; }
                finally { select.disabled = close.disabled = false; }
            };
        } catch (err) { error.textContent = err.message; }
        finally { select.disabled = false; }
    }
    select.onchange = load;
    load();
}

function trainingPasswords(parent, rows) {
    if (!rows.length) return showToast(window.panelText('No hay miembros asignados.'),'error');
    const {box,close,form,error} = trainingDialog(parent,'Cambiar contraseñas');
    form.innerHTML = `<label><input type="checkbox" name="random" checked> Generar contraseñas aleatorias</label>
        <label>Nueva contraseña<input class="form-control" type="password" autocomplete="new-password"
            name="password" required minlength="6" maxlength="128" disabled></label>
        <button type="submit" class="btn btn-primary">Cambiar contraseñas</button>`;
    const selected = trainingList(form,rows);
    const {random,password} = form.elements;
    random.onchange = () => { password.disabled = random.checked; password.value = ''; };
    form.onsubmit = async e => {
        e.preventDefault();
        if (close.disabled) return;
        const user_ids = selected();
        if (!user_ids.length || user_ids.length>500) {
            error.textContent = window.panelText('Seleccione entre 1 y 500 cuentas.');
            return;
        }
        if (!panelConfirm('Se cerrarán las sesiones de las cuentas seleccionadas. ¿Continuar?')) return;
        const body = {user_ids,random:random.checked};
        if (!body.random) body.password = password.value;
        close.disabled = true;
        error.textContent = '';
        try {
            const result = await api('/api/agent/members/passwords',{method:'POST',body});
            form.replaceChildren();
            form.onsubmit = null;
            error.textContent = window.panelText('Contraseñas actualizadas');
            if (result.results.length) {
                form.innerHTML = '<p>Copie las contraseñas ahora. No se mostrarán al cerrar.</p>' +
                    '<textarea class="form-control" translate="no" readonly rows="8"></textarea>' +
                    '<button class="btn btn-secondary" type="button">Copiar</button>';
                const output = form.querySelector('textarea');
                const names = new Map(rows.map(r=>[r.id,r.name]));
                output.value = result.results.map(r=>names.get(r.id)+'\t'+r.password).join('\n');
                form.querySelector('button').onclick = async () => {
                    output.select();
                    try { await navigator.clipboard.writeText(output.value); }
                    catch { error.textContent = window.panelText('Copie el texto seleccionado.'); }
                };
            }
        } catch (err) { error.textContent = err.message; }
        finally { close.disabled = false; }
    };
}
