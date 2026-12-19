// Staff records are independent of login credentials and report grants.
function staffButton() {
    return '<button type="button" class="btn btn-secondary btn-sm" data-staff onclick="openStaff()">' +
        smsText('Personal y números de empleado','员工档案与工号') + '</button>';
}

function openStaff() {
    const viewer = state.user, lead = viewer.group_lead;
    const t = smsText, esc = escapeHtml;
    const box = document.createElement('dialog');
    box.style.cssText = 'width:min(960px,96vw);max-height:88vh;overflow:auto;border:1px solid #dce3ee;border-radius:16px;margin:auto;padding:22px;color:inherit';
    document.querySelector('#page-content').append(box);
    box.onclose = () => box.remove();
    box.innerHTML = `<div class="flex-between"><h2>${t('Personal y cuentas de trabajo','员工档案与工作账户')}</h2>
        <button class="btn btn-secondary btn-sm" data-close>${t('Cerrar','关闭')}</button></div>
        <p class="text-secondary mb-3">${t('Hasta dos cuentas por persona. La solicitud no libera la cuenta hasta su aprobación. El acceso sigue con la cuenta de trabajo.',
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
            reject:t('Rechazar','驳回'),release:t('Desvincular','管理员解绑')};
        const btn = (key,label) => `<button type="button" class="btn btn-secondary btn-sm" data-action="${key}">${label}</button>`;
        body.innerHTML = `<div class="flex-between mb-3" style="margin-top:16px"><strong>${list.length} ${t('personas','名员工')} ·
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
                ${p.enabled?'':t(' · Inactivo',' · 已停用')}</td><td>${lead ?
                (p.bindings.length>=2?'2 / 2':choices?`<select class="form-control"><option value="">${t('Elegir cuenta','选择账户')}</option>${choices}</select>${btn('bind',t('Vincular','绑定'))}`:t('Sin cuentas libres','无空闲账户')) :
                esc(owner?.username || '—')+' '+btn('edit',t('Editar','编辑'))}</td><td></td>`;
            if (viewer.role === 'admin') {
                row.cells[0].insertAdjacentHTML('beforeend','<br>'+btn('docs',t('Documentos','证件资料')));
                row.querySelector('[data-action=docs]').onclick = () => openStaffDocuments(box,p,viewer);
            }
            if (!p.bindings.length) row.cells[3].textContent='—';
            for (const b of p.bindings) {
                const area = document.createElement('div');
                const actions = lead ? (b.pending?[]:['request']) : (b.pending?['approve','reject']:['release']);
                area.innerHTML = `<strong>${esc(b.username)}</strong> · ${esc(formatDate(b.started_at))}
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

async function openStaffDocuments(parent, profile, viewer) {
    const t = smsText;
    const labels = {identity:t('Número de identificación','身份证号'),portrait:t('Foto del empleado','员工照片'),
        front:t('Identificación · frente','身份证正面'),back:t('Identificación · reverso','身份证反面')};
    const panel = document.createElement('dialog');
    panel.style.cssText='width:min(580px,94vw);max-height:88vh;overflow:auto;border:1px solid #dce3ee;border-radius:14px;margin:auto;padding:20px;color:inherit';
    parent.append(panel);
    panel.onclose=()=>panel.remove();
    panel.innerHTML=`<div class="flex-between"><h3></h3><button class="btn btn-secondary btn-sm">${t('Cerrar','关闭')}</button></div>
        <p class="text-secondary"></p><p>${t('JPG, PNG o WebP · 4 MB y 16 MP por foto. Los campos vacíos conservan los datos guardados.',
        '支持 JPG、PNG、WebP，每张限 4 MB 和 1600 万像素。留空保留原资料。')}</p>
        <p role="status"></p><form autocomplete="off"></form><div data-preview></div>`;
    const get = selector => panel.querySelector(selector);
    get('h3').textContent=profile.number+' · '+profile.full_name;
    get('p').textContent=t('Cuentas vinculadas','已绑定账户')+' · '+(profile.bindings.map(b=>b.username).join(', ')||'—');
    get('button').onclick=()=>panel.close();
    panel.showModal();
    const form=get('form'), status=get('[role=status]'), preview=get('[data-preview]');
    const valid=()=>panel.open && panel.isConnected && state.user===viewer;
    const call = (action,body=new FormData())=>{
        body.set('action',action);
        return api('/api/staff/'+profile.id+'/documents',{method:'POST',body,headers:{'X-Work-User':String(viewer.id)}});
    };
    async function run(fn) {
        if (!valid() || form.inert) return;
        form.inert=true;
        preview.replaceChildren();
        status.textContent=t('Procesando…','处理中…');
        try {
            await fn();
        } catch(e) {status.textContent=e.message;}
        finally {form.inert=false;}
    }
    async function load(message) {
        const info=await call('summary');
        if (!valid()) return;
        status.textContent=message;
        form.replaceChildren();
        for (const [key,title] of Object.entries(labels)) {
            const line=document.createElement('div');
            line.style.marginBottom='12px';
            const saved=info.fields.includes(key);
            line.innerHTML=`<label style="display:block">${title} · <small></small>
                <input class="form-control" name="${key}" ${key==='identity'?'type="text" maxlength="48" autocomplete="off" spellcheck="false"':'type="file" accept="image/jpeg,image/png,image/webp"'}></label>`;
            line.querySelector('small').textContent=saved?(key==='identity'?info.masked:t('Guardado','已保存')):t('Pendiente','待补充');
            if (saved) {
                const view=document.createElement('button');
                view.type='button';
                view.className='btn btn-secondary btn-sm';
                view.textContent=t('Ver','查看');
                view.onclick=()=>run(async()=>{
                    const body=new FormData();
                    body.set('field',key);
                    const result=await call('view',body);
                    if (!valid()) return;
                    status.textContent='';
                    const hide=document.createElement('button');
                    hide.type='button';
                    hide.className='btn btn-secondary btn-sm';
                    hide.textContent=t('Ocultar','隐藏');
                    hide.onclick=()=>preview.replaceChildren();
                    preview.append(hide);
                    const item=document.createElement(key==='identity'?'p':'img');
                    if (key==='identity') item.textContent=result.value;
                    else {item.src='data:image/jpeg;base64,'+result.value; item.alt=title; item.style.cssText='display:block;max-width:100%';}
                    preview.append(item);
                    preview.scrollIntoView({block:'nearest'});
                });
                line.append(view);
            }
            form.append(line);
        }
        form.insertAdjacentHTML('beforeend',`<button type="submit" class="btn btn-primary btn-sm">${t('Guardar documentos','保存证件资料')}</button>`);
        form.onsubmit=e=>{
            e.preventDefault();
            const body=new FormData();
            for (const input of form.querySelectorAll('input')) {
                if (input.type==='file' && input.files.length) body.set(input.name,input.files[0]);
                if (input.type==='text' && input.value.trim()) body.set(input.name,input.value.trim());
            }
            if (!Array.from(body.keys()).length) {status.textContent=t('Sin cambios','未填写新资料');return;}
            body.set('version',info.version);
            run(async()=>{
                await call('save',body);
                if (valid()) await load(t('Guardado','已保存'));
            });
        };
    }
    await run(()=>load(''));
}
