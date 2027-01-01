import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';
import { escapeHtml, formatDate } from '../core/format.js';

import {units} from '../pages/intervals.js';
import { downloadSheet } from '../core/spreadsheet.js';

export function openStaff(initialTeam) {
    const box = document.createElement('dialog');
    box.style.cssText = 'width:min(960px,96vw);max-height:88vh;overflow:auto;border:1px solid #dce3ee;border-radius:16px;margin:auto;padding:22px;color:inherit';
    document.querySelector('#page-content').append(box);
    box.onclose = () => box.remove();
    mountStaff(box, initialTeam);
    box.showModal();
    return box;
}

export function mountStaff(container, initialTeam, options={}) {
    const modal=container.matches('dialog');
    const box=modal?container:document.createElement('section');
    if(!modal){
        box.className='staff-bindings';
        container.replaceChildren(box);
    }
    const viewer = state.user, lead = viewer.group_lead, training = viewer.role === 'trainer';
    const t = smsText, esc = escapeHtml;
    const message=(es,n)=>t(es,window.panelLabels[es]||es).replace('{n}',n);
    const manager=['admin','team_admin'].includes(viewer.role);
    if(manager)box.dataset.attendance='';
    let timer, countdown;
    const observer=new MutationObserver(()=>{
        if(box.isConnected)return;
        clearTimeout(timer);
        clearTimeout(countdown);
        observer.disconnect();
    });
    box.innerHTML = `<div class="flex-between"><h2>${training?t('Personal y cuentas','培训绑号'):t('Personal y cuentas de trabajo','员工档案与工作账户')}</h2>
        ${modal?`<button class="btn btn-secondary btn-sm" data-close>${t('Cerrar','关闭')}</button>`:''}</div>
        <p class="text-secondary mb-3">${training?t('Hasta dos cuentas por persona. Desvinculación inmediata.','每人最多两个培训账户，解绑立即生效。'):t('Una cuenta por persona. La segunda requiere aprobación y se rechaza tras 10 minutos sin respuesta. Al desvincular se renueva la contraseña y se cierra la sesión.',
        '默认每人绑定 1 个账户。第 2 个账户需管理员审批，10 分钟无回复自动驳回。解绑生效时自动改密并踢下线。')}</p>
        ${training?'':`<div class="mb-3"><button data-bindings class="btn btn-secondary">Cuentas de trabajo</button>
        <button data-log class="btn btn-secondary">Relevos diarios</button></div>`}
        <div style="display:flex;gap:10px;flex-wrap:wrap">
        <select data-team class="form-control" style="width:auto"></select>
        <input class="form-control" style="flex:1;min-width:180px" type="search" placeholder="${t('Número, nombre o cuenta','搜索工号、姓名或账户')}">
        <button data-refresh class="btn btn-secondary btn-sm">${t('Actualizar','刷新')}</button></div>
        <p role="alert" style="color:#b42318"></p><div data-body></div>`;
    const $ = s => box.querySelector(s);
    if(modal)$('[data-close]').onclick = () => { if(!busy) box.close(); };
    if(modal)box.oncancel = e => { if(busy)e.preventDefault(); };
    const team = $('[data-team]'), query = $('input'), body = $('[data-body]'), error = $('[role=alert]');
    team.hidden=Boolean(options.externalTeam);
    const choicesFor = rows => rows.map(r => `<option value="${esc(String(r.id))}" translate="no">${esc(r.username)}</option>`).join('');
    let journal=false, data, busy = false, generation = 0;
    const valid = () => box.isConnected && state.user === viewer;
    async function refresh() {
        const seq = ++generation;
        clearTimeout(timer);
        clearTimeout(countdown);
        observer.disconnect();
        const selected=options.externalTeam || team.value || initialTeam;
        query.hidden=journal;
        error.textContent = '';
        body.textContent = t('Cargando…','加载中…');
        try {
            const next = await api('/api/staff'+(selected?'?team='+selected:''));
            if (!valid() || seq !== generation) return;
            data = next;
            if (training) for (const p of data.profiles) p.number = p.training_number;
            team.innerHTML = choicesFor(data.teams);
            team.value = data.team;
            if(journal) showJournal();
            else render();
            if(!training&&!journal){
                startCountdown();
                observer.observe(document.body,{childList:true,subtree:true});
                if(data.morning)timer=setTimeout(()=>{
                    if(valid()&&!busy)refresh();
                },data.cutoff_ms+100);
            }
        } catch(e) {
            if (seq === generation) { body.textContent = ''; error.textContent = e.message; }
        }
    }
    function startCountdown(){
        const clocks=[...body.querySelectorAll('[data-bind-clock]')];
        if(!clocks.length)return;
        const start=performance.now();
        function tick(){
            if(!valid())return;
            let expired=false;
            for(const el of clocks){
                const left=Math.max(0,Math.ceil((Number(el.dataset.bindClock)-(performance.now()-start))/1000));
                el.textContent=[Math.floor(left/60),left%60].map(n=>String(n).padStart(2,'0')).join(':');
                if(!left)expired=true;
            }
            if(expired&&!busy)return refresh();
            countdown=setTimeout(tick,1000);
        }
        tick();
    }
    async function save(action, fields) {
        if (busy || !valid()) return;
        busy = true;
        team.disabled = $('[data-refresh]').disabled = true;
        // Keep the host mounted until a password receipt can be displayed.
        if(options.controls)options.controls.inert=true;
        body.inert = true;
        try {
            const {custom_base_micros:custom,...rest}=fields;
            const payload={action,team:data.team,...rest};
            const requestBody=custom==null?payload:JSON.stringify(payload).slice(0,-1)+',"custom_base_micros":'+custom+'}';
            const result=await api('/api/staff'+(fields.items?'/bindings/batch-unbind':''),{method:'POST',body:requestBody,
                headers:{'Content-Type':'application/json','X-Work-User':String(viewer.id)}});
            if (!valid()) return;
            if(result.rotated_passwords?.length) receipt(result.rotated_passwords);
            if(manager)window.dispatchEvent(new Event('staff-bindings-changed'));
            await refresh();
            if(result.requested) error.textContent=t('Solicitud enviada','解绑申请已提交');
        } catch(e) {
            error.textContent = e.message;
            error.scrollIntoView({block:'nearest'});
        } finally {
            busy = false;
            if(options.controls)options.controls.inert=false;
            body.inert = team.disabled = $('[data-refresh]').disabled = false;
        }
    }
    function adjudicate(action, fields, title) {
        const d=document.createElement('dialog');
        d.className='hire';
        d.innerHTML=`<form><h3>${esc(title)}</h3>
            ${[['none',t('Jornada completa','正常出勤（不扣薪）')],
               ['half',t('Media jornada · ausencia con base ajustable','半勤（按缺勤计，管理员定额底薪）')],
               ['full',t('Ausencia (sin pago)','缺勤（扣除当日全部底薪与奖金）')]]
              .map(([v,label])=>`<p><label><input type="radio" name="ruling" required value="${v}">${label}</label></p>`).join('')}
            <label hidden data-half>${t('Base opcional por persona (por defecto 50%)','每人底薪（可留空，默认各自 50%）')}
                <input inputmode="decimal" data-base pattern="[0-9]+([.][0-9]{1,6})?"></label>
            <label>${t('Nota','备注')}<input name="note" maxlength="200"></label>
            <button type="button">${t('Cancelar','取消')}</button><button class="primary">${t('Confirmar','确认')}</button></form>`;
        body.append(d);
        d.onclose=()=>d.remove();
        d.querySelector('button').onclick=()=>d.close();
        const input=d.querySelector('[data-base]');
        d.onchange=e=>{
            if(e.target.name==='ruling')d.querySelector('[data-half]').hidden=input.disabled=e.target.value!=='half';
        };
        input.oninput=()=>input.setCustomValidity('');
        d.querySelector('form').onsubmit=e=>{
            e.preventDefault();
            const args={...fields,...Object.fromEntries(new FormData(e.target))};
            if(args.ruling==='half'&&input.value.trim()){
                try{
                    args.custom_base_micros=units(input.value,6);
                }catch{
                    input.setCustomValidity(t('Número inválido','金额无效'));
                    input.reportValidity();
                    return;
                }
            }
            d.close();
            save(action,args);
        };
        d.showModal();
    }
    function receipt(rows) {
        const d=document.createElement('dialog');
        d.className='hire';
        d.innerHTML=`<h2>Contraseñas nuevas</h2><p>Guárdalas antes de cerrar.</p>
            <textarea readonly translate="no" autocomplete="off" rows="8" cols="40"></textarea>
            <button data-copy>Copiar todo</button><button data-dismiss>Cerrar</button>`;
        const text=d.querySelector('textarea');
        text.value=rows.map(r=>r.username+'\t'+r.password).join('\n');
        rows.length=0;
        d.querySelector('[data-copy]').onclick=async e=>{
            const button=e.currentTarget;
            try{await navigator.clipboard.writeText(text.value);button.textContent=t('Copiado','已复制');}
            catch{text.select();}
        };
        d.querySelector('[data-dismiss]').onclick=()=>d.close();
        d.onclose=()=>{text.value='';d.remove();};
        box.append(d);
        d.showModal();
    }
    function filter() {
        const q = query.value.trim().toLowerCase(), only=$('[data-absent]')?.checked;
        for (const row of body.querySelectorAll('tr[data-search]')) {
            row.hidden=!row.dataset.search.includes(q) || (only && !row.querySelector('[data-hit="0"]'));
            for(const cell of row.querySelectorAll('[data-hit]')){
                cell.hidden=only && cell.dataset.hit==='1';
                if(cell.hidden||row.hidden)for(const c of cell.querySelectorAll('input'))c.checked=false;
            }
        }
        syncSelection();
    }
    const visibleChecks=()=>[...body.querySelectorAll('[data-pick]:enabled')].filter(c=>!c.closest('[hidden]'));
    function syncSelection(){
        const all=body.querySelector('[data-select-all]');
        if(!all)return;
        const visible=visibleChecks(), picked=visible.filter(c=>c.checked);
        all.disabled=!visible.length;
        all.checked=visible.length>0 && picked.length===visible.length;
        all.indeterminate=picked.length>0 && !all.checked;
        $('[data-selection]').textContent=message('Cuentas seleccionadas: {n}',picked.length)+
            (manager&&picked.length?' · '+message('Pendientes: {n}',picked.filter(c=>c.item.pending).length):'');
    }
    function showJournal(){
        const events={schedule_unbind:t('Desvinculación por horario','排班自动解绑'),same_day_assign:'Asignación',morning_unbind:'Desvinculación matutina',
            no_checkin_unbind:'Sin entrada a las 09:30',approved_unbind:'Desvinculación autorizada'};
        body.innerHTML=`<form class="hire-actions">
            <label>Desde<input type="date" name="date_from" value="${data.work_date_ve}" required></label>
            <label>Hasta<input type="date" name="date_to" value="${data.work_date_ve}" required></label>
            ${lead?'':`<select name="lead_id"><option value="">Todos los líderes</option>${choicesFor(data.leaders)}</select>`}
            <select name="event_type"><option value="">Todos los eventos</option>
            ${Object.entries(events).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select>
            <input name="q" placeholder="${t('Número, nombre o cuenta','工号、姓名或账号')}"><button>Consultar</button>
            ${data.can_export?'<button type="button" data-export>Exportar Excel</button>':''}</form>
            <div class="table-container"><table><thead><tr><th>Hora VE</th><th>Líder</th><th>Empleado</th>
            <th>Cuenta</th><th>Evento</th><th>Operador</th><th>Entrada</th><th>Clave renovada</th><th>${t('Nota','备注')}</th></tr></thead><tbody></tbody></table></div>`;
        const form=$('form'), table=$('tbody');
        let seq=0;
        async function load(download=false){
            const params=new URLSearchParams(new FormData(form));
            params.set('team',data.team);
            const url='/api/staff/handover-log';
            const id=++seq;
            error.textContent='';
            try{
                if(download){await downloadSheet(url+'/export?'+params,'relevos.xlsx');return;}
                table.textContent='';
                const {rows}=await api(url+'?'+params);
                if(!valid()||!table.isConnected||id!==seq)return;
                for(const r of rows){
                    const row=table.insertRow();
                    for(const v of [r.time_ve,r.leader,r.number+' · '+r.full_name,r.username,events[r.event_type],
                        r.actor||t('Sistema','系统'),r.checked_in?'✓':'—',r.password_rotated?'✓':'—',r.note])
                        row.insertCell().textContent=v||'—';
                }
                if(!rows.length)table.insertRow().insertCell().textContent=t('Sin resultados','暂无记录');
            }catch(e){if(form.isConnected&&seq===id)error.textContent=e.message;}
        }
        form.onsubmit=e=>{e.preventDefault();load();};
        if(data.can_export)form.querySelector('[data-export]').onclick=()=>load(true);
        load();
    }
    function batch() {
        function selectWhere(matches){
            for(const c of visibleChecks())c.checked=matches(c);
            syncSelection();
        }
        $('[data-absent]').onchange=filter;
        $('[data-select-all]').onchange=e=>selectWhere(()=>e.target.checked);
        $('[data-select]').onclick=()=>selectWhere(c=>c.dataset.hit==='0');
        function submit(approve){
            const selected=visibleChecks().filter(c=>c.checked);
            const picked=approve?selected.filter(c=>c.item.pending):selected;
            const skipped=selected.length-picked.length;
            error.textContent='';
            if(approve&&!picked.length)
                return error.textContent=message('No hay solicitudes pendientes en la selección.');
            if(!lead&&!approve&&picked.some(c=>c.item.pending))
                return error.textContent=message('Usa «Aprobar en lote» o desmarca las solicitudes pendientes.');
            if(!picked.length||picked.length>200)
                return error.textContent=message('Selecciona de 1 a 200 cuentas.');
            const button=$(approve?'[data-approve]':'[data-batch]');
            const missing=picked.filter(c=>c.alert).length;
            const notice=missing?t(' · Sin sueldo base por ausencia: ',' · 缺卡绑定不计当日底薪：')+missing:'';
            const title=button.textContent+' · '+picked.length+
                (skipped?' ('+message('Sin solicitud, omitidas: {n}',skipped)+')':'')+notice;
            if(!lead && missing<picked.length && (approve || !data.morning))
                return adjudicate(approve?'approve':'release',{items:picked.map(c=>c.item)},title);
            if(!confirm(title+'?'))return;
            if(missing===picked.length)confirmAbsence(picked);
            else save(approve?'approve':lead?'request':'release',{items:picked.map(c=>c.item)});
        }
        $('[data-batch]').onclick=()=>submit(false);
        if(!lead)$('[data-approve]').onclick=()=>submit(true);
        function confirmAbsence(picked){
            save('confirm_absence',{items:picked.map(c=>({...c.item,late_checkin_ve:c.alert.late_checkin_ve}))});
        }
        if(!$('[data-select-absent]'))return;
        $('[data-select-absent]').onclick=()=>selectWhere(c=>c.alert?.late_checkin_ve===null);
        $('[data-confirm-absent]').onclick=()=>{
            const picked=visibleChecks().filter(c=>c.checked);
            if(!picked.length||picked.length>200||picked.some(c=>!c.alert)){
                error.textContent=t('Seleccione de 1 a 200 cuentas marcadas en rojo.','请选择 1–200 个红标账号。');
                return;
            }
            const late=picked.filter(c=>c.alert.late_checkin_ve).length;
            if(confirm(t('Desvincular sin sueldo base, aprobar solicitudes pendientes y renovar claves',
                         '确认按缺卡解绑、批准相关待审申请并改密，所选绑定不计当日底薪')+' · '+picked.length+
                       t(' · Entradas tardías: ',' · 其中迟到已上线：')+late+'?'))
                confirmAbsence(picked);
        };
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
        const pending = p => p.pending_bind?2:Number(p.bindings.some(b=>b.pending));
        const list = data.profiles.sort((a,b)=>pending(b)-pending(a));
        const labels = {request:data.morning?t('Desvincular y renovar clave','解绑并重置密码'):t('Solicitar baja del vínculo','申请解绑'), approve:t('Aprobar','批准解绑'),
            reject:t('Rechazar','驳回'),release:t('Desvincular',training?'解绑':'管理员解绑')};
        const btn = (key,label) => `<button type="button" class="btn btn-secondary btn-sm" data-action="${key}">${label}</button>`;
        const ask=lead&&!data.morning;
        const alerts=new Map((data.no_checkin_alerts?.items||[]).map(r=>[r.binding_id,r]));
        body.innerHTML = `${training?'':`<p><strong>${data.morning?
            'Antes de las 09:30 VE · sin aprobación':'Desde las 09:30 VE · los líderes necesitan aprobación'}</strong></p>
            ${data.monitored?'':'<p>Control de entrada desactivado</p>'}
            ${alerts.size?`<section class="absence-banner" data-absence-banner translate="no">
                <strong>${alerts.size} · ${t('Estas cuentas no ficharon antes de las 09:30 VE. Confirme si desea desvincularlas.',
                    '以下账号今日 09:30 VE 前未打卡，请确认是否解绑。')}</strong>
                <div><button data-select-absent class="btn btn-secondary btn-sm">${t('Seleccionar solo sin entrada','一键勾选仍未上线账号')}</button>
                <button data-confirm-absent class="btn btn-danger btn-sm">${t('Desvincular selección','批量解绑选中')}</button></div></section>`:''}
            <label><input type="checkbox" data-absent> Solo sin entrada</label>
            <button data-select class="btn btn-secondary btn-sm">Seleccionar sin entrada</button>
            <button data-batch class="btn btn-primary btn-sm">${ask?'Solicitar desvinculación en lote':'Desvincular y renovar claves en lote'}</button>
            ${lead?'':'<button data-approve class="btn btn-secondary btn-sm">Aprobar en lote</button>'}
            <strong data-selection aria-live="polite" translate="no"></strong>`}
            ${training && !data.pool_size ? '<p>Solicite al administrador que agregue cuentas de capacitación.</p>' : ''}
            <div class="flex-between mb-3"  style="margin-top:16px"><strong>${list.length} ${t('personas','名员工')}
            ${training?'':` · ${t('Desvinculaciones pendientes','待审批解绑')} ${list.flatMap(p=>p.bindings).filter(b=>b.pending).length} ·
            ${t('Segundas cuentas pendientes','待审批双号绑定')} ${list.filter(p=>p.pending_bind).length}`}</strong>
            ${lead?'':btn('new',t('Alta de empleado','新增员工'))}</div>
            ${lead?'':`<form class="card mb-3" style="padding:14px" hidden>
             <label>${t('Número único · permanente','唯一工号 · 保存后不可改')}<input required name="number" maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9_.\\-]{0,39}" class="form-control"></label>
             <label>${t('Nombre','姓名')}<input required name="full_name" maxlength="100" class="form-control"></label>
             <label>${t('Líder','所属组长')}<select class="form-control" name="owner"><option value="">${t('Sin asignar','暂不分配')}</option>${choicesFor(data.leaders)}</select></label>
             <label><input name="enabled" type="checkbox"> ${t('Activo','在职')}</label>
             <button class="btn btn-primary btn-sm">${t('Guardar','保存')}</button>
             <button type="button" data-cancel class="btn btn-secondary btn-sm">${t('Cancelar','取消')}</button></form>`}
            <div class="table-container"><table><thead><tr><th>${t('Número','工号')}</th><th>${t('Nombre','姓名')}</th>
            <th>${lead?t('Asignar cuenta','绑定账户'):t('Líder','所属组长')}</th><th>${t('Cuentas vinculadas','已绑定账户')}</th></tr></thead><tbody></tbody></table></div>`;
        if (!lead) $('[data-action=new]').onclick=()=>edit(null);
        const choices = choicesFor(data.accounts);
        for (const p of list) {
            const row = $('tbody').insertRow();
            const q=p.pending_bind, second=!training&&p.bindings.length===1;
            const action=second&&!manager?'request_bind':'bind';
            row.dataset.search = [p.number,p.full_name,q?.username,...p.bindings.map(b=>b.username)].join(' ').toLowerCase();
            const owner = data.leaders.find(l=>l.id===p.lead_id);
            function assignment(){
                if(manager&&(!p.enabled||p.resigned))return '';
                if(q&&!manager)return '';
                if((p.slot_count ?? p.bindings.length)>=2)return '2 / 2';
                if(!choices)return t('Sin cuentas libres','无空闲账户');
                return `<select class="form-control"><option value="">${t('Elegir cuenta','选择账户')}</option>${choices}</select>
                    ${btn(action,second&&!manager?t('Solicitar 2.ª cuenta','申请绑定第 2 个'):t('Vincular','绑定'))}`;
            }
            row.innerHTML = `<td><strong translate="no">${esc(p.number)}</strong></td><td><span translate="no">${esc(p.full_name)}</span>
                ${training||p.enabled?'':t(' · Inactivo',' · 已停用')}</td><td>${manager?'<span translate="no">'+esc(owner?.username||'—')+'</span> '+btn('edit',t('Editar','编辑'))+'<br>':''}${assignment()}</td><td></td>`;
            if(q){
                const bar=document.createElement('div');
                bar.dataset.pendingBind='';
                bar.className='absence-banner';
                bar.innerHTML=`<strong translate="no">${esc(q.username)}</strong> ·
                    ${t('Solicitante','申请人')} <span translate="no">${esc(q.requester)}</span>
                    <b translate="no" data-bind-clock="${Number(q.expires_in_ms)}"></b>
                    ${lead?btn('cancel_bind',t('Retirar','撤回')):
                      btn('approve_bind',t('Aprobar','批准绑定'))+btn('reject_bind',t('Rechazar','驳回'))}`;
                for(const button of bar.querySelectorAll('button')){
                    button.onclick=()=>save(button.dataset.action,{request_id:q.id});
                }
                row.cells[2].append(bar);
            }
            if(!lead||training) row.cells[0].insertAdjacentHTML('beforeend','<br>'+btn('files',t('Ver adjuntos','证件与照片')));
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
                row.cells[0].insertAdjacentHTML('beforeend','<br>'+btn('docs',t('Editar documento ID','修改证件号')));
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
                const actions = training ? ['release'] : lead ? (b.pending&&!data.morning?[]:['request']) : (b.pending?['approve','reject']:['release']);
                area.innerHTML = `<strong translate="no">${esc(b.username)}</strong> · ${esc(formatDate(b.started_at))}
                    ${training?'<span>Vinculada por</span> <span translate="no">'+esc(b.binder)+'</span>':''}
                    ${b.pending?t('Pendiente','待审批')+' <span translate="no">'+esc(b.requester)+'</span>':''}
                    ${actions.map(k=>btn(k,labels[k])).join(' ')}`;
                row.cells[3].append(area);
                for (const button of area.querySelectorAll('button')) button.onclick=()=>{
                    const k=button.dataset.action;
                    const absence=alerts.get(b.id);
                    const notice=absence&&k!=='reject'?t(' · Sin sueldo base por ausencia',' · 缺卡绑定不计当日底薪')+
                        (absence.late_checkin_ve?' · '+absence.late_checkin_ve+' VE':''):'';
                    const item={profile:p.id,account:b.account_id,binding:b.id,...(b.pending?{pending:b.pending}:{})};
                    const title=labels[k]+' · '+p.number+' / '+b.username+notice;
                    if(!training&&!lead&&!absence&&(k==='approve'||(k==='release'&&!data.morning)))
                        return adjudicate(k,item,title);
                    if (!confirm(title+'?'))return;
                    if(notice)save('confirm_absence',{items:[{...item,late_checkin_ve:absence.late_checkin_ve}]});
                    else save(k,item);
                };
            }
            if (!lead) row.querySelector('[data-action=edit]').onclick=()=>edit(p);
            const bind = row.querySelector('[data-action='+action+']');
            if (bind) bind.onclick=()=>{
                const select = row.querySelector('select');
                if (select.value && confirm(p.number+' · '+p.full_name+' → '+select.selectedOptions[0].text+'?'))
                    save(action,{profile:p.id,account:Number(select.value)});
            };
        }
        if(!training){
            $('thead tr').insertAdjacentHTML('afterbegin','<th><label><input type="checkbox" data-select-all> Seleccionar</label></th>');
            $('thead tr').insertAdjacentHTML('beforeend','<th>Entrada de hoy (VE)</th>');
            for(const [i,row] of [...$('tbody').rows].entries()){
                const left=row.insertCell(0), right=row.insertCell();
                for(const [j,b] of list[i].bindings.entries()){
                    const hit=Number(b.checked_in);
                    row.cells[4].children[j].dataset.hit=hit;
                    const label=document.createElement('label');
                    label.translate=false;
                    label.style.whiteSpace='nowrap';
                    label.dataset.hit=hit;
                    if(!lead||!b.pending||data.morning){
                        const c=document.createElement('input');
                        c.type='checkbox';
                        c.dataset.pick=b.id;
                        c.onchange=syncSelection;
                        c.alert=alerts.get(b.id);
                        c.dataset.hit=hit;
                        c.item={profile:list[i].id,account:b.account_id,binding:b.id,...(b.pending?{pending:b.pending}:{})};
                        label.append(c);
                    }
                    label.append(' '+b.username);
                    left.append(label,document.createElement('br'));
                    const status=document.createElement('div');
                    status.translate=false;
                    status.dataset.hit=hit;
                    status.textContent=b.username+' · '+(b.checkin_time_ve||t('Sin entrada','未打卡'));
                    const alert=alerts.get(b.id);
                    if(alert){
                        row.classList.add('absence-row');
                        const badge=document.createElement('b');
                        badge.className='absence-badge';
                        badge.translate=false;
                        badge.textContent=alert.late_checkin_ve?
                            t('Entrada tardía ','迟到已上线 ')+alert.late_checkin_ve.slice(0,5):
                            t('Sin fichar 09:30','09:30 未打卡');
                        status.replaceChildren(b.username+' ',badge);
                    }
                    right.append(status);
                }
            }
            batch();
        }
        filter();
    }
    if(!training){
        $('[data-log]').onclick=()=>{if(!busy){journal=true;refresh();}};
        $('[data-bindings]').onclick=()=>{if(!busy){journal=false;refresh();}};
    }
    if(manager)box.addEventListener('attendance',({detail})=>{
        if(!valid()||busy||journal||!data||!body.querySelector('tbody'))return;
        const items=detail.items.filter(r=>r.team_id===data.team);
        const ids=rows=>rows.map(r=>r.id).sort().join(',');
        const dual=detail.pending_bind_requests?.items.filter(r=>r.team_id===data.team);
        if(dual && ids(dual)!==ids(data.profiles.map(p=>p.pending_bind).filter(Boolean)))return refresh();
        // Discard obsolete checkbox selections if a late check-in or a release changed the list.
        if(detail.work_date_ve!==data.work_date_ve ||
           JSON.stringify(items)!==JSON.stringify(data.no_checkin_alerts.items))refresh();
    });
    team.onchange = () => {query.value='';refresh();};
    query.oninput = filter;
    $('[data-refresh]').onclick = refresh;
    refresh();
    return box;
}
