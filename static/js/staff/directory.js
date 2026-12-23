import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';
import { escapeHtml, formatDate } from '../core/format.js';

export function openStaff() {
    const viewer = state.user, lead = viewer.group_lead, training = viewer.role === 'trainer';
    const t = smsText, esc = escapeHtml;
    const box = document.createElement('dialog');
    box.style.cssText = 'width:min(960px,96vw);max-height:88vh;overflow:auto;border:1px solid #dce3ee;border-radius:16px;margin:auto;padding:22px;color:inherit';
    document.querySelector('#page-content').append(box);
    box.onclose = () => box.remove();
    box.innerHTML = `<div class="flex-between"><h2>${training?t('Personal y cuentas','培训绑号'):t('Personal y cuentas de trabajo','员工档案与工作账户')}</h2>
        <button class="btn btn-secondary btn-sm" data-close>${t('Cerrar','关闭')}</button></div>
        <p class="text-secondary mb-3">${training?t('Hasta dos cuentas por persona. Desvinculación inmediata.','每人最多两个培训账户，解绑立即生效。'):t('Hasta dos cuentas por persona. La solicitud no libera la cuenta hasta su aprobación. El acceso sigue con la cuenta de trabajo.',
        '每人最多绑定两个工作账户。解绑经管理员批准后生效。仍使用工作账户登录。')}</p>
        <div style="display:flex;gap:10px;flex-wrap:wrap">
        <select data-team class="form-control" style="width:auto"></select>
        <input class="form-control" style="flex:1;min-width:180px" type="search" placeholder="${t('Número, nombre o cuenta','搜索工号、姓名或账户')}">
        <button data-refresh class="btn btn-secondary btn-sm">${t('Actualizar','刷新')}</button></div>
        <p role="alert" style="color:#b42318"></p><div data-body></div>`;
    const $ = s => box.querySelector(s);
    $('[data-close]').onclick = () => box.close();
    box.showModal();
    const team = $('[data-team]'), query = $('input'), body = $('[data-body]'), error = $('[role=alert]');
    const options = rows => rows.map(r => `<option value="${r.id}">${esc(r.username)}</option>`).join('');
    let data, busy = false, generation = 0;
    const valid = () => box.isConnected && state.user === viewer;
    async function refresh() {
        const seq = ++generation;
        error.textContent = '';
        body.textContent = t('Cargando…','加载中…');
        try {
            const next = await api('/api/staff'+(team.value?'?team='+team.value:''));
            if (!valid() || seq !== generation) return;
            data = next;
            if (training) for (const p of data.profiles) p.number = p.training_number;
            team.innerHTML = options(data.teams);
            team.value = data.team;
            render();
        } catch(e) {
            if (seq === generation) { body.textContent = ''; error.textContent = e.message; }
        }
    }
    async function save(action, fields) {
        if (busy || !valid()) return;
        busy = true;
        team.disabled = $('[data-refresh]').disabled = true;
        body.inert = true;
        try {
            await api('/api/staff',{method:'POST',body:{action,team:data.team,...fields},
                headers:{'Content-Type':'application/json','X-Work-User':String(viewer.id)}});
            if (valid()) await refresh();
        } catch(e) {
            error.textContent = e.message;
            error.scrollIntoView({block:'nearest'});
        } finally {
            busy = false;
            body.inert = team.disabled = $('[data-refresh]').disabled = false;
        }
    }
    function filter() {
        const q = query.value.trim().toLowerCase();
        for (const row of box.querySelectorAll('tbody tr')) row.hidden = !row.dataset.search.includes(q);
    }
    function edit(p) {
        const form = $('form');
        form.hidden = false;
        form.elements.number.value = p?.number || '';
        form.elements.number.disabled = !!p;
        form.elements.full_name.value = p?.full_name || '';
        form.elements.owner.value = p?.lead_id || '';
        form.elements.enabled.checked = p ? !!p.enabled : true;
        form.elements.enabled.parentElement.hidden = !p;
        form.onsubmit = e => {
            e.preventDefault();
            const fields = {full_name:form.elements.full_name.value.trim(),lead_id:Number(form.elements.owner.value)||null};
            if (p) save('edit',{...fields,profile:p.id,revision:p.revision,enabled:form.elements.enabled.checked});
            else save('create',{...fields,number:form.elements.number.value.trim()});
        };
        form.querySelector('[data-cancel]').onclick = () => form.hidden = true;
        form.querySelector('input:not(:disabled)').focus();
    }
    function render() {
        const pending = p => p.bindings.some(b=>b.pending);
        const list = data.profiles.sort((a,b)=>Number(pending(b))-Number(pending(a)));
        const labels = {request:t('Solicitar baja del vínculo','申请解绑'), approve:t('Aprobar','批准解绑'),
            reject:t('Rechazar','驳回'),release:t('Desvincular',training?'解绑':'管理员解绑')};
        const btn = (key,label) => `<button type="button" class="btn btn-secondary btn-sm" data-action="${key}">${label}</button>`;
        body.innerHTML = `${training && !data.pool_size ? '<p>Solicite al administrador que agregue cuentas de capacitación.</p>' : ''}
            <div class="flex-between mb-3"  style="margin-top:16px"><strong>${list.length} ${t('personas','名员工')} ·
            ${list.flatMap(p=>p.bindings).filter(b=>b.pending).length} ${t('pendientes','项待审批')}</strong>
            ${lead?'':btn('new',t('Alta de empleado','新增员工'))}</div>
            ${lead?'':`<form class="card mb-3" style="padding:14px" hidden>
             <label>${t('Número único · permanente','唯一工号 · 保存后不可改')}<input required name="number" maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]{0,39}" class="form-control"></label>
             <label>${t('Nombre','姓名')}<input required name="full_name" maxlength="100" class="form-control"></label>
             <label>${t('Líder','所属组长')}<select class="form-control" name="owner"><option value="">${t('Sin asignar','暂不分配')}</option>${options(data.leaders)}</select></label>
             <label><input name="enabled" type="checkbox"> ${t('Activo','在职')}</label>
             <button class="btn btn-primary btn-sm">${t('Guardar','保存')}</button>
             <button type="button" data-cancel class="btn btn-secondary btn-sm">${t('Cancelar','取消')}</button></form>`}
            <div class="table-container"><table><thead><tr><th>${t('Número','工号')}</th><th>${t('Nombre','姓名')}</th>
            <th>${lead?t('Asignar cuenta','绑定账户'):t('Líder','所属组长')}</th><th>${t('Cuentas vinculadas','已绑定账户')}</th></tr></thead><tbody></tbody></table></div>`;
        if (!lead) $('[data-action=new]').onclick=()=>edit(null);
        const choices = options(data.accounts);
        for (const p of list) {
            const row = $('tbody').insertRow();
            row.dataset.search = [p.number,p.full_name,...p.bindings.map(b=>b.username)].join(' ').toLowerCase();
            const owner = data.leaders.find(l=>l.id===p.lead_id);
            row.innerHTML = `<td><strong>${esc(p.number)}</strong></td><td>${esc(p.full_name)}
                ${training||p.enabled?'':t(' · Inactivo',' · 已停用')}</td><td>${lead ?
                ((p.slot_count ?? p.bindings.length) >= 2?'2 / 2':choices?`<select class="form-control"><option value="">${t('Elegir cuenta','选择账户')}</option>${choices}</select>${btn('bind',t('Vincular','绑定'))}`:t('Sin cuentas libres','无空闲账户')) :
                esc(owner?.username || '—')+' '+btn('edit',t('Editar','编辑'))}</td><td></td>`;
            if(!lead||training) row.cells[0].insertAdjacentHTML('beforeend','<br>'+btn('files','Ver adjuntos'));
            if(!lead||training) row.querySelector('[data-action=files]').onclick=async()=>{
                const {preview}=await import('./preview.js');
                if(!valid()) return;
                const dialog=document.createElement('dialog');
                dialog.className='hire';
                dialog.innerHTML='<button>Cerrar</button><section data-docs></section>';
                box.append(dialog);
                dialog.querySelector('button').onclick=()=>dialog.close();
                dialog.onclose=()=>dialog.remove();
                dialog.showModal();
                const fields=['resume','portrait'];
                if(viewer.role==='admin') fields.push('front','identity');
                preview(dialog,{id:p.id,preview_fields:fields});
            };
            if (viewer.role === 'admin') {
                row.cells[0].insertAdjacentHTML('beforeend','<br>'+btn('docs',t('Documentos','证件资料')));
                row.querySelector('[data-action=docs]').onclick = async () => {
                    try {
                        const docs = await import('./documents.js');
                        if (valid()) await docs.openStaffDocuments(box,p,viewer);
                    } catch {
                        error.textContent = t('Documentos no disponibles','证件资料暂时不可用');
                    }
                };
            }
            if (!p.bindings.length) row.cells[3].textContent='—';
            for (const b of p.bindings) {
                const area = document.createElement('div');
                const actions = training ? ['release'] : lead ? (b.pending?[]:['request']) : (b.pending?['approve','reject']:['release']);
                area.innerHTML = `<strong>${esc(b.username)}</strong> · ${esc(formatDate(b.started_at))}
                    ${training?'<span>Vinculada por</span> <span translate="no">'+esc(b.binder)+'</span>':''}
                    ${b.pending?t('Pendiente','待审批')+' '+esc(b.requester):''}
                    ${actions.map(k=>btn(k,labels[k])).join(' ')}`;
                row.cells[3].append(area);
                for (const button of area.querySelectorAll('button')) button.onclick=()=>{
                    const k=button.dataset.action;
                    if (confirm(labels[k]+' · '+p.number+' / '+b.username+'?'))
                        save(k,{profile:p.id,account:b.account_id,binding:b.id,...(b.pending?{pending:b.pending}:{})});
                };
            }
            if (!lead) row.querySelector('[data-action=edit]').onclick=()=>edit(p);
            const bind = row.querySelector('[data-action=bind]');
            if (bind) bind.onclick=()=>{
                const select = row.querySelector('select');
                if (select.value && confirm(p.number+' · '+p.full_name+' → '+select.selectedOptions[0].text+'?'))
                    save('bind',{profile:p.id,account:Number(select.value)});
            };
        }
        filter();
    }
    team.onchange = () => {query.value='';refresh();};
    query.oninput = filter;
    $('[data-refresh]').onclick = refresh;
    refresh();
}
