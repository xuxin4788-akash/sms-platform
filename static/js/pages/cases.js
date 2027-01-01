import {downloadSheet,importDialog} from '../core/spreadsheet.js';
import {smsText} from '../core/i18n.js';
import {mappingEditor} from './mapping.js';
import {editor,conflicts,duplicateMessage,fingerprint,orderError} from './intervals.js';
import {api} from '../core/api.js';
import {escapeHtml,formatDate} from '../core/format.js';
import {state} from '../core/state.js';

const esc = value => escapeHtml(String(value ?? '')).replaceAll('"','&quot;').replaceAll("'",'&#39;');
const literalAgent=v=>`<span translate="no">${esc(v)}</span>`;
const templates = {
    import_mapping:{columns:{},skip_summary_rows:true},
    priority_scoring:{dpd_weights:{M0:1},amount_weights:{small:1,medium:2,large:3},no_touch_days_bonus:0,promise_overdue_bonus:0},
    bonus_tiers:{metric:'recovery_rate',buckets:{M0:[{min:0,max:10000,rate_bps:200,flat_bonus_micros:0}]}}
};
const kinds = {import_mapping:'Mapa de columnas',priority_scoring:'Prioridad',bonus_tiers:'Reglas de bonos',
    daily_summary:'Resumen diario',repayment:'Pagos',assignment:'Asignaciones'};
const results = {external:'Otro equipo (solo clasificación)',unmatched_staff:'Sin gestor',unmatched_case:'Sin caso',invalid_row:'Fila inválida',
    active:'Asignado',matched:'Vinculado',duplicate:'Duplicado',committed:'Importado',voided:'Anulado'};
function ruleName(rule) {
    const name = esc(rule.name);
    if (rule.kind !== 'bonus_tiers') return name;
    const spec = JSON.parse(rule.spec_json);
    const keys = spec.mode === 'interval'
        ? spec.entries.map(e=>e.bucket+' · '+e.country.toUpperCase())
        : Object.keys(spec.buckets || {}).map(key=>key+' · —');
    const extra = keys.length > 3 ? ' +'+(keys.length-3) : '';
    return name+'<br><small translate="no">'+esc(keys.slice(0,3).join(' / ')+extra)+'</small>';
}

const pretty = obj => JSON.stringify(obj,null,2);
const button = (text,action,id='') => `<button type="button" data-action="${action}" data-id="${esc(id)}">${text}</button>`;
const options = rows => rows.map(r=>`<option translate="no" value="${esc(r.id)}">${esc(r.name)}</option>`).join('');
const table = (heads,rows) => `<div class="case-scroll"><table><thead><tr>${heads.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>'<tr>'+row.map(cell=>'<td>'+cell+'</td>').join('')+'</tr>').join('')}</tbody></table></div>`;
const badge = text => `<span class="badge" data-ui>${text}</span>`;
const summary = b => b.external_rows!=null?
    table(['Filas','Válidas','Equipo vinculado','Otro equipo (solo clasificación)','Equipo sin vincular','Duplicadas','Inválidas','Total'],
        [[b.total_rows,b.valid_rows,b.matched_rows,b.external_rows,b.unmatched_rows,b.duplicate_rows,b.invalid_rows,money(b.total_amount_micros)]]):
    table(['Filas','Válidas','Duplicadas','Inválidas','Sin vincular','Total'],
    [[b.total_rows,b.valid_rows,b.duplicate_rows,b.error_rows,b.unmatched_rows,money(b.total_amount_micros)]]);
const tabs = {clients:'Clientes',rules:'Reglas',upload:'Importar',history:'Lotes',
    performance:'Rendimiento y bonos'};

// Format integers directly, including BIGINT strings outside Number's safe range.
function fixed(value, digits) {
    if(BigInt(value)<0n)return '-'+fixed(-BigInt(value),digits);
    const raw=BigInt(value).toString().padStart(digits+1,'0');
    const decimals=raw.slice(-digits).replace(/0+$/,'').padEnd(2,'0');
    return raw.slice(0,-digits)+'.'+decimals;
}
const money=value=>fixed(value,6);
const display=value=>esc(value||'—');
const staffName=r=>display([r.staff_number,r.staff_name].filter(Boolean).join(' · '));

function bonusTable(data,download) {
    const lead=data.group_by==='lead', s=data.summary;
    const bonus=r=>{
        if(r.bonus_currency)return money(r.bonus_micros)+' '+esc(r.bonus_currency);
        if(r.bonus_usdt_micros!=null)return money(r.bonus_usdt_micros)+' USDT · '+money(r.bonus_bob_micros)+' BOB';
        return money(r.bonus_micros);
    };
    const metrics=r=>[display(r.staff_country?.toUpperCase()),r.assigned_count,money(r.assigned_amount_micros),r.collected_count,
        money(r.collected_amount_micros),fixed(r.recovery_rate_bps,2)+'%',fixed(r.count_recovery_rate_bps,2)+'%',bonus(r)];
    const rows=data.items.flatMap(r=>{
        const name=lead?display(r.lead_name):staffName(r);
        return [[`<strong>${name}</strong>`,badge('Total'),...metrics(r)],
            ...r.buckets.map(b=>[name,data.stage_source==='account_stage'&&b.bucket==='SIN_ETAPA'?badge('Sin etapa'):display(b.bucket),...metrics(b)])];
    });
    rows.push([badge('Total'),'—',...metrics(s)]);
    return `<p><span>Sin vincular</span> ${s.unmatched_count} · <span>Importe sin vincular</span> ${money(s.unmatched_amount_micros)}</p>
        <a href="${esc(download)}" download>Exportar CSV</a>`+
        '<p>El bono estimado se calcula sobre todo el intervalo. Consulte Nómina y bonos para ver el acumulado diario real.</p>'+
        table([lead?'Líder':'Gestor',data.stage_source==='account_stage'?'Etapa':'Tramo','País','Casos','Importe asignado','Pagos','Cobrado','Recuperación','Recup. cant.','Bono estimado'],rows);
}

async function analyticsView(view,tab,clients,rules,team,actions,stages) {
    const kind='bonus_tiers';
    view.innerHTML=`<form>
        <label>Cliente<select name="client_id" required>${options(clients)}</select></label>
        <label>Desde<input name="date_from" type="date"></label>
        <label>Hasta<input name="date_to" type="date"></label>
        <label>País del empleado<select name="country"><option value="">Todos</option><option value="ve">Venezuela</option><option value="bo">Bolivia</option></select></label>
        <label>Agrupar por<select name="group_by"><option value="staff">Gestor</option><option value="lead">Líder</option></select></label>
        <label>Criterio<select name="stage_source"><option value="account_stage">Por etapa de cuenta</option><option value="case_bucket">Por tramo del caso</option></select></label>
        <label>Etapa o tramo<span data-filter></span></label>
        <label>Regla<select name="rule_version_id"></select></label>
        <button class="selected">Consultar</button></form><section aria-live="polite"></section>`;
    const form=view.querySelector('form'), f=form.elements, results=view.querySelector('section');
    function versions() {
        const choices=rules.filter(r=>r.kind===kind&&(!r.client_id||r.client_id===f.client_id.value));
        f.rule_version_id.innerHTML='<option value="">Regla activa</option>'+options(
            choices.map(r=>({...r,name:r.name+' · v'+r.version+(r.archived_at?' · '+window.panelText('Archivada'):'')})));
    }
    function buckets(){
        const filter=form.querySelector('[data-filter]');
        if(f.stage_source.value==='case_bucket'){
            filter.innerHTML='<input name="bucket" maxlength="120">';
            return;
        }
        const rows=stages.filter(s=>s.client_id===f.client_id.value)
            .map(s=>({id:s.code,name:s.code+(s.is_active?'':' '+window.panelText('(Inactivo)'))}));
        filter.innerHTML='<select name="bucket"><option value="">Todas</option>'+options(rows)+
            '<option value="SIN_ETAPA">SIN_ETAPA</option></select>';
    }
    versions();
    buckets();
    f.stage_source.onchange=buckets;
    f.client_id.onchange=()=>{versions();buckets();};
    let revision=0;
    form.oninput=()=>{revision++;results.replaceChildren();};
    async function query() {
        const current=revision;
        const params=new URLSearchParams(new FormData(form));
        params.set('team_id',team);
        const data=await api('/api/cases/'+tab+'?'+params);
        if(current!==revision) return;
        for(const k of ['date_from','date_to']) {
            f[k].value=data[k];
            params.set(k,data[k]);
        }
        // Preserve the empty selector for CSV so all active rules participate.
        const applied=data.active_rules || (data.rule?[data.rule]:[]);
        const info=applied.length?applied.map(r=>
            `<span translate="no">${esc(r.name)} · v${esc(r.version)}</span>`).join(' / '):
            '<span>Sin regla de bonos activa</span>';
        const currency=clients.find(c=>c.id===f.client_id.value).currency;
        results.innerHTML=`<p>${info} · ${esc(currency)}</p>`+(data.items.length?'':'<p>Sin datos</p>')+
            bonusTable(data,'/api/cases/performance/export?'+params);
    }
    actions.save=query;
    if(clients.length) await query();
    else results.textContent='Sin datos';
}

async function mount(host) {
    const route=new URLSearchParams(location.hash.split('?')[1]);
    const shortcut=route.get('tab')==='rules';
    if(shortcut)history.replaceState(history.state,'','#/case-imports');
    const teams = state.user.role==='admin' ? (await api('/api/teams')).teams : [state.user];
    host.innerHTML = `<section class="case-panel"><header><h1>Importación de cartera</h1>
        <select aria-label="Equipo" ${teams.length<=1?'hidden':''}>${options(teams.map(t=>({id:t.id,name:t.label||t.username})))}</select></header>
        <nav>${Object.entries(tabs).map(([key,t])=>button(t,'tab',key)).join('')}</nav>
        <p role="alert"></p><article></article></section>`;
    const panel=host.querySelector('.case-panel'), team=panel.querySelector('select'), alert=panel.querySelector('[role=alert]');
    if(shortcut&&teams.some(t=>String(t.id)===route.get('team')))team.value=route.get('team');
    let active='clients', busy=false,showInactive=false;
    async function run(fn) {
        if (busy) return;
        busy=true;
        team.disabled=true;
        alert.textContent='';
        try { await fn(); }
        catch(e) { alert.textContent=e.message; }
        finally { busy=false; team.disabled=false; }
    }
    async function render(tab, draft) {
        active=tab;
        for (const b of panel.querySelectorAll('nav button')) b.classList.toggle('selected',b.dataset.id===tab);
        const view=document.createElement('article');
        panel.querySelector('article').replaceWith(view);
        if (!team.value) { alert.textContent='Seleccione un equipo'; return; }
        const base='/api/cases/', suffix='?team_id='+team.value;
        const get=path=>api(base+path+suffix);
        const historyRules=()=>api(base+'rules'+suffix+'&include_archived=1');
        const post=(path,body={},method='POST')=>api(base+path+suffix,{method,body});
        const $=selector=>view.querySelector(selector);
        const {clients}=await get('clients');
        const labeled=clients.map(c=>({...c,name:c.name+(c.is_active?'':' '+window.panelText('(Inactivo)'))}));
        const clientName=id=>esc(labeled.find(c=>c.id===id)?.name);
        const probe=data=>post('imports/headers',data);
        const actions={};
        view.onclick=e=>{
            const b=e.target.closest('button[data-action]');
            if (b) run(()=>actions[b.dataset.action](b.dataset.id,b));
        };
        view.onsubmit=e=>{
            e.preventDefault();
            run(()=>actions.save(Object.fromEntries(new FormData(e.target))));
        };
        if (tab==='performance') {
            await analyticsView(view,tab,labeled,(await historyRules()).rules,team.value,actions,(await get('stages')).stages);
        } else if (tab==='clients') {
            const {stages}=await get('stages');
            const list=id=>stages.filter(s=>s.client_id===id&&s.is_active).map(s=>esc(s.code)).join(', ');
            const row=()=>`<label>Código<input data-code maxlength="32" required></label>`;
            const stage=el=>({code:el.querySelector('[data-code]').value});
            view.innerHTML=`<form><label>Código<input name="code" required maxlength="120"></label>
                <label>Cliente<input name="name" required maxlength="120"></label>
                <label>País<input name="country" placeholder="MX" required pattern="[A-Za-z]{2}"></label>
                <label>Moneda<input name="currency" placeholder="MXN" required pattern="[A-Za-z]{3}"></label>
                <button class="selected">Crear cliente</button>
                <fieldset><legend>Etapas</legend><div data-initial></div>${button('+ Agregar etapa','add')}</fieldset></form>
                ${button('Importar clientes y etapas','importClients')}
                <label><input type="checkbox" data-inactive ${showInactive?'checked':''}>Mostrar inactivos</label>`+
                table(['Código','Cliente','País','Moneda','Estado','Etapas','Cuentas activas','Lotes','Acciones'],clients.filter(c=>showInactive||c.is_active).map(c=>[
                    esc(c.code),esc(c.name),esc(c.country),esc(c.currency),badge(c.is_active?'Activo':'Inactivo'),list(c.id)||'—',c.active_account_count,c.batch_count,button('Editar','edit',c.id)+
                    button('Etapas','manage',c.id)+button(c.is_active?'Desactivar':'Activar','toggle',c.id)]));
            actions.add=()=>$('[data-initial]').insertAdjacentHTML('beforeend','<div class="stage-row">'+row()+button('Quitar','remove')+'</div>');
            actions.remove=(_,b)=>b.parentElement.remove();
            actions.save=async data=>{
                data.stages=[...view.querySelectorAll('[data-initial] > div')].map(stage);
                await post('clients',data);await render(tab);
            };
            actions.importClients=()=>importDialog(panel,{
                title:'Importar clientes y etapas',
                fields:'<button type="button" data-template>1. Descargar plantilla actual</button><p>2. Complete y suba la plantilla con hasta 500 clientes.</p>',
                template:()=>downloadSheet(base+'clients/import-template'+suffix,'plantilla_clientes_etapas.xlsx'),
                url:base+'clients/import'+suffix,
                summary:r=>smsText(`Clientes nuevos: ${r.clients_created}, existentes: ${r.clients_updated}. Etapas nuevas: ${r.stages_created}, restauradas: ${r.stages_reactivated}, actualizadas: ${r.stages_updated}.`,
                    `新增甲方 ${r.clients_created}，已有甲方 ${r.clients_updated}；新增阶段 ${r.stages_created}，恢复 ${r.stages_reactivated}，更新 ${r.stages_updated}。`),
                refresh:()=>render(tab)
            });
            actions.manage=id=>{
                const dialog=document.createElement('dialog');
                dialog.className='stage-manager';
                panel.append(dialog);
                dialog.innerHTML=`<h2>${clientName(id)}</h2><label><input type="checkbox" data-removed>Mostrar eliminadas</label>
                   <div data-list></div><form>${row()}<button class="selected">Agregar etapa</button></form>
                   <p role="alert"></p><button data-close>Cerrar</button>`;
                const removed=dialog.querySelector('[data-removed]');
                function draw(){
                    dialog.querySelector('[data-list]').innerHTML=stages.filter(s=>s.client_id===id&&(s.is_active||removed.checked)).map(s=>
                        `<form data-sid="${esc(s.id)}">${esc(s.code)}${s.is_active?'<button type="button" data-disable>Quitar</button>':'<button>Restaurar</button>'}</form>`).join('');
                }
                removed.onchange=draw;
                draw();
                let saving=false,changed=false;
                async function save(form,disable=false){
                    const sid=form.dataset.sid, old=stages.find(s=>s.id===sid);
                    if(saving)return;
                    if(disable&&old.account_count&&!confirm(smsText('Se conservan historial y cuentas actuales. No se permiten nuevas asignaciones. ¿Continuar?','保留历史业绩与在用记录，新账号不可再选。继续吗？')))return;
                    saving=true;
                    const error=dialog.querySelector('[role=alert]');
                    error.textContent='';
                    try{
                        const result=sid?await post('stages/'+sid,{is_active:!disable},'PUT'):
                            await post('stages',{...stage(form),client_id:id});
                        const prior=stages.find(s=>s.id===result.id);
                        if(prior)Object.assign(prior,result);else stages.push({...result,account_count:0});
                        changed=true;
                        form.reset();
                        draw();
                    }catch(e){error.textContent=e.message;}finally{saving=false;}
                }
                dialog.onsubmit=e=>{e.preventDefault();save(e.target);};
                dialog.onclick=e=>{
                    if(e.target.closest('[data-disable]'))save(e.target.closest('form'),true);
                    if(e.target.closest('[data-close]')&&!saving)dialog.close();
                };
                dialog.oncancel=e=>{if(saving)e.preventDefault();};
                dialog.onclose=()=>{dialog.remove();if(changed)run(()=>render(tab));};
                dialog.showModal();
            };
            $('[data-inactive]').onchange=e=>{
                showInactive=e.target.checked;
                run(()=>render(tab));
            };
            actions.edit=id=>{
                const c=clients.find(c=>c.id===id);
                const dialog=document.createElement('dialog');
                dialog.className='stage-manager client-edit';
                panel.append(dialog);
                dialog.innerHTML=`<h2>Editar cliente</h2><form>
                    <label>Código<input name="code" maxlength="120" required></label>
                    <label>Cliente<input name="name" maxlength="120" required></label>
                    <label>País<input name="country" readonly></label>
                    <label>Moneda<input name="currency" readonly></label>
                    <button class="selected">Guardar</button><button type="button">Cancelar</button>
                    <p role="alert"></p></form>`;
                const form=dialog.querySelector('form');
                for(const key of ['code','name','country','currency'])form.elements[key].value=c[key];
                const cancel=form.querySelector('[type=button]');
                cancel.onclick=()=>{if(!cancel.disabled)dialog.close();};
                dialog.oncancel=e=>{if(cancel.disabled)e.preventDefault();};
                dialog.onclose=()=>dialog.remove();
                form.onsubmit=async e=>{
                    e.preventDefault();
                    const save=form.querySelector('.selected');
                    if(save.disabled)return;
                    save.disabled=cancel.disabled=true;
                    try{
                        await post('clients/'+id,{code:form.elements.code.value,name:form.elements.name.value},'PUT');
                        dialog.close();
                        await run(()=>render(tab));
                    }catch(err){
                        form.querySelector('p').textContent=err.message.startsWith('HTTP 409')?
                            window.panelText('El código ya existe.'):err.message;
                    }finally{save.disabled=cancel.disabled=false;}
                };
                dialog.showModal();
            };
            actions.toggle=async id=>{
                const c=clients.find(c=>c.id===id);
                const warning=window.panelText('No podrá importar archivos, asignar etapas ni crear reglas. Se conservan el rendimiento y la nómina. Puede reactivar el cliente en cualquier momento.');
                const count=c.active_account_count;
                if(c.is_active&&!confirm(c.name+'\n'+warning+(count?'\n'+window.panelText('Cuentas activas')+' · '+count:'')))return;
                await post('clients/'+id,{is_active:!c.is_active},'PUT');
                await render(tab);
            };
        } else if (tab==='rules') {
            const {rules}=await get('rules');
            const owners=new Map(),intervals=new Map();
            for(const r of rules){
                if(r.kind!=='bonus_tiers')continue;
                const spec=JSON.parse(r.spec_json);
                if(spec.mode!=='interval')continue;
                const keys=spec.entries.map(e=>fingerprint(r.client_id,e));
                intervals.set(r.id,keys);
                for(const key of keys)if(!owners.has(key)||owners.get(key).version<r.version)owners.set(key,r);
            }
            const latest=new Map([...owners].map(([key,r])=>[key,r.id]));
            let editing=null,previous=null,source=new Set();
            const archived=new Map();
            view.innerHTML=`<form><div data-editing hidden><strong>En edición</strong> · <span translate="no"></span>
                <span>Se creará una nueva versión y se archivará la anterior.</span>
                <label><input type="checkbox" data-auto>Activar al guardar</label>${button('Cancelar edición','cancel')}</div>
                <label>Cliente<select name="client_id"><option value="">Todo el equipo</option>${options(clients.filter(c=>c.is_active))}</select></label>
                <label>Tipo<select name="kind">${Object.keys(templates).map(k=>`<option value="${k}">${kinds[k]}</option>`).join('')}</select></label>
                <label>Nombre de la regla<input name="name" required maxlength="120"></label>
                <strong data-classic hidden>JSON clásico</strong>
                <fieldset data-editor hidden></fieldset>
                <fieldset data-map hidden></fieldset>
                <textarea name="spec" translate="no" spellcheck="false" rows="12" required></textarea>
                ${button('Formatear JSON','format')}<button class="selected">Guardar nueva versión</button>
                <output aria-live="polite"></output></form>`+
                table(['Cliente','Tipo','Nombre de la regla','Versión','Estado','Acciones'],rules.map(r=>[
                    r.client_id?clientName(r.client_id):badge('Todo el equipo'),badge(kinds[r.kind]),ruleName(r),
                    esc(r.version),r.is_active?badge('Activo'):badge('Inactivo'),button('Editar','edit',r.id)+
                    button('Copiar','copy',r.id)+(r.is_active?button('Desactivar','deactivate',r.id):button('Activar','activate',r.id))+
                    button('Eliminar','archive',r.id)]))+
                '<details data-history><summary>Mostrar eliminadas e historial</summary><section></section><pre translate="no"></pre></details>';
            const history=$('[data-history]');
            history.ontoggle=()=>{
                if(!history.open||archived.size)return;
                run(async()=>{
                    const rows=(await historyRules()).rules.filter(r=>r.archived_at);
                    for(const row of rows)archived.set(row.id,row);
                    history.querySelector('section').innerHTML=table(['Cliente','Tipo','Nombre de la regla','Versión','Estado','Acciones'],
                        rows.map(r=>[r.client_id?clientName(r.client_id):badge('Todo el equipo'),badge(kinds[r.kind]),ruleName(r),
                            esc(r.version),badge('Archivada')+' '+esc(formatDate(r.archived_at)),button('Ver','view',r.id)+button('Copiar','copy',r.id)]));
                });
            };
            const f=$('form').elements;
            const classic=$('[data-classic]'), root=$('[data-editor]');
            const ui=editor(root,(await get('stages')).stages,f.client_id,check);
            const map=$('[data-map]');
            let mapping,timer,revision=0;
            function predecessor(){
                return previous&&(previous.client_id||'')===f.client_id.value?previous.id:null;
            }
            function duplicate(){
                if(f.kind.value!=='bonus_tiers')return false;
                return !root.hidden&&conflicts(ui.entries(),f.client_id.value,latest,predecessor(),source);
            }
            function check() {
                const n=++revision;
                clearTimeout(timer);
                if(alert.dataset.duplicate){
                    alert.textContent='';
                    delete alert.dataset.duplicate;
                }
                const invalid=mapping&&!mapping.valid();
                $('form > button.selected').disabled=!!invalid||!!f.client_id.querySelector('[data-legacy]');
                if(invalid||(!root.hidden&&ui.entries().some(e=>!e.bucket))){
                    $('output').textContent='';
                    return;
                }
                const conflict=duplicate();
                $('output').style.color=conflict?'var(--danger, #b42318)':'';
                if(conflict){
                    $('output').textContent=duplicateMessage;
                    return;
                }
                $('output').textContent='…';
                timer=setTimeout(async()=>{
                    try {
                        const body={kind:f.kind.value,spec:mapping?mapping.value():f.spec.value};
                        const payload=root.hidden?body:
                            `{"kind":"bonus_tiers","spec":${ui.spec()},"sample":${ui.sample()}}`;
                        const r=await post('rules/validate',payload);
                        if (n===revision) $('output').innerHTML= r.bonus_micros==null?'Regla válida':
                            '<span>Bono estimado</span> '+money(r.bonus_micros)+' '+esc(r.bonus_currency);
                    } catch(err) {
                        if(n===revision)$('output').textContent=err.message===orderError
                            ?err.message:'Revise la regla o la muestra';
                    }
                },350);
            }
            function edit(kind, spec, raw) {
                const bonus=kind==='bonus_tiers';
                const visual=bonus&&(!raw||spec.mode==='interval');
                classic.hidden=!(bonus&&!visual);
                root.hidden=root.disabled=!visual;
                map.hidden=map.disabled=kind!=='import_mapping';
                const area=document.createElement('div');
                map.replaceChildren(area);
                mapping=map.hidden?null:mappingEditor(area,{spec,probe,change:check});
                f.spec.hidden=visual||!!mapping;
                f.spec.required=!f.spec.hidden;
                $('[data-action=format]').hidden=bonus||!!mapping;
                f.kind.value=kind;
                f.spec.value=visual?'':raw||pretty(spec);
                if(visual)ui.load(raw);
                (visual?$('[data-trial]'):$('form')).append($('output'));
                check();
            }
            function selectClient(id){
                f.client_id.querySelector('[data-legacy]')?.remove();
                const old=labeled.find(c=>c.id===id&&!c.is_active);
                if(old){
                    const option=new Option(old.name,id);
                    option.setAttribute('translate','no');
                    option.dataset.legacy='';
                    option.disabled=true;
                    f.client_id.add(option);
                }
                f.client_id.value=id||'';
            }
            f.client_id.onchange=()=>{
                f.client_id.querySelector('[data-legacy]')?.remove();
                check();
            };
            f.kind.onchange=()=>{
                previous=null;
                source=new Set();
                edit(f.kind.value,templates[f.kind.value]);
            };
            f.spec.oninput=check;
            actions.format=()=>{f.spec.value=pretty(JSON.parse(f.spec.value));check();};
            function openRule(id,copy){
                const r=archived.get(id)||rules.find(x=>x.id===id);
                editing=copy?null:r;
                f.kind.disabled=!!editing;
                $('[data-editing]').hidden=copy;
                $('[data-editing] [translate]').textContent=r.name+' v'+r.version;
                $('[data-auto]').checked=$('[data-auto]').disabled=!!r.is_active;
                $('form > button.selected').textContent=window.panelText(copy?'Guardar nueva versión':'Guardar cambios');
                previous=!copy&&intervals.has(id)?r:null;
                source=new Set(copy?intervals.get(id):[]);
                selectClient(r.client_id);
                f.name.value=copy?r.name.slice(0,112)+' - copia':r.name;
                edit(r.kind,JSON.parse(r.spec_json),r.spec_json);
                f.name.focus();
            }
            actions.view=id=>{history.querySelector('pre').textContent=pretty(JSON.parse(archived.get(id).spec_json));};
            actions.edit=id=>openRule(id,false);
            actions.cancel=()=>render(tab);
            actions.deactivate=async id=>{await post('rules/'+id+'/deactivate');await render(tab);};
            actions.archive=async id=>{
                const r=rules.find(x=>x.id===id);
                const question=r.is_active?'¿Desactivar y eliminar esta regla?':'¿Eliminar esta regla?';
                if(!confirm(window.panelText(question)+'\n'+r.name+' v'+r.version+'\n'+
                    window.panelText('Se conservarán los resultados y las importaciones anteriores.')))return;
                await post('rules/'+id+'/archive',{deactivate:!!r.is_active});
                await render(tab);
            };
            actions.copy=id=>openRule(id,true);
            actions.save=async data=>{
                if(duplicate()){
                    alert.dataset.duplicate='1';
                    throw Error(smsText(duplicateMessage,'同甲方、同阶段、同员工国家不可保存两套规则，请修改甲方、阶段或员工国家中的至少一项'));
                }
                if(f.client_id.querySelector('[data-legacy]'))return;
                if(mapping){
                    if(!mapping.valid())return;
                    data.spec=mapping.value();
                }
                if(!root.hidden)data.spec=ui.spec();
                if(editing)Object.assign(data,{kind:editing.kind,replace_version_id:editing.id,activate_new:$('[data-auto]').checked});
                await post('rules',data);
                await render(tab);
            };
            actions.activate=async id=>{await post('rules/'+id+'/activate');await render(tab);};
            if(draft){
                f.client_id.value=draft.cid;
                edit('import_mapping',draft.mapping);
            }else edit('bonus_tiers',templates.bonus_tiers);
        } else if (tab==='upload') {
            const {rules}=await get('rules');
            view.innerHTML=`<form><label>Cliente<select required name="client_id">${options(clients.filter(c=>c.is_active))}</select></label>
                <label>Tipo<select name="kind"><option value="assignment">Asignaciones</option><option value="repayment">Pagos</option><option value="daily_summary">Resumen diario</option></select></label>
                <label>Fecha de negocio (VE)<input type="date" name="business_date"></label>
                <label>Mapa de columnas<select name="rule_version_id"></select></label>
                <label class="drop">Arrastre un archivo CSV o XLSX (10 MB máx.)<input type="file" required name="file" accept=".csv,.xlsx"></label>
                <fieldset data-upload-map hidden></fieldset>
                <button class="selected" disabled>Vista previa</button></form><section></section>`;
            const form=$('form'), f=form.elements, result=$('section');
            let revision=0,mapping,ruleId;
            const holder=$('[data-upload-map]'), preview=$('form button.selected');
            function clear(){revision++;result.replaceChildren();}
            form.oninput=clear;
            function detect(){
                clear();
                preview.disabled=true;
                const file=f.file.files[0], kind=f.kind.value;
                const area=document.createElement('div');
                holder.replaceChildren(area);
                holder.hidden=!file;
                if(!file)return;
                const matches=rules.filter(r=>r.kind==='import_mapping'&&r.is_active);
                const rule=f.rule_version_id.value?rules.find(r=>r.id===f.rule_version_id.value):
                    matches.find(r=>r.client_id===f.client_id.value)||matches.find(r=>!r.client_id);
                const change=()=>{
                    if(!area.isConnected)return;
                    clear();
                    preview.disabled=!mapping?.valid();
                };
                mapping=null;
                ruleId=rule?.id;
                mapping=mappingEditor(area,{kind,file,ruleId,spec:rule?JSON.parse(rule.spec_json):{},probe,change});
            }
            f.file.onchange=f.kind.onchange=f.rule_version_id.onchange=detect;
            f.client_id.onchange=()=>{
                clear();
                f.rule_version_id.innerHTML='<option value="">Regla activa o detección automática</option>'+
                    options(rules.filter(r=>r.kind==='import_mapping'&&(!r.client_id||r.client_id===f.client_id.value))
                        .map(r=>({id:r.id,name:r.name+' · v'+r.version+(r.is_active?' ✓':'')})));
                detect();
            };
            f.client_id.onchange();
            $('.drop').ondragover=e=>e.preventDefault();
            $('.drop').ondrop=e=>{e.preventDefault();clear();f.file.files=e.dataTransfer.files;detect();};
            actions.save=async()=>{
                clear();
                if(!mapping?.valid())return;
                const seq=revision,data=new FormData(form);
                if(mapping.changed()){
                    data.delete('rule_version_id');
                    data.set('override',JSON.stringify(mapping.value()));
                }else if(ruleId)data.set('rule_version_id',ruleId);
                else data.delete('rule_version_id');
                const p=await post('imports/preview',data);
                if (seq!==revision) return;
                result.innerHTML=summary(p)+
                    button('Guardar mapa como regla','draft')+
                    (f.kind.value==='daily_summary'?
                        table(['Fila','Gestor','Fecha','Tramo del caso','Casos asignados','Pagos efectivos','Moneda','Monto','Estado'],
                            p.preview.map(r=>[r.row_num,literalAgent(r.raw_agent_ref),esc(r.work_date_ve),esc(r.bucket),
                                esc(r.assigned_count),esc(r.effective_collected_count),esc(r.currency),
                                r.result==='invalid_row'?'—':money(r.effective_collected_amount_micros),badge(results[r.result])])):
                    table(['Fila','Caso','Fecha','Moneda','Monto','Estado'],p.preview.map(r=>[
                        r.row_num,esc(r.external_case_id),esc(r.assigned_date||r.paid_date_ve),esc(r.currency),
                        r.result==='invalid_row'?'—':money(r.paid_amount_micros??r.total_due_micros??r.principal_micros??0),badge(results[r.result])])))+
                    button('Confirmar importación','commit');
                actions.draft=()=>render('rules',{cid:data.get('client_id'),mapping:mapping.draft(p.mapping)});
                actions.commit=async()=>{
                    if (seq!==revision) return;
                    data.set('business_date',p.business_date);
                    data.set('file_sha256',p.file_sha256);
                    if (p.rule_version_id) data.set('rule_version_id',p.rule_version_id);
                    else data.set('override',JSON.stringify(p.mapping));
                    await post('imports/commit',data);
                    await render('history');
                };
            };
        } else {
            const {batches}=await get('imports');
            view.innerHTML='<section></section>'+table(['Fecha','Cliente','Tipo','Archivo','Válidas','Sin vincular','Estado','Acciones'],
                batches.map(b=>[esc(b.business_date),clientName(b.client_id),badge(kinds[b.kind]),esc(b.filename),
                    b.valid_rows,b.unmatched_rows,badge(results[b.status]),button('Ver','detail',b.id)+
                    (b.status==='committed'?button('Anular','void',b.id):'')]));
            actions.void=async id=>{
                const reason=prompt(window.panelText('Motivo de anulación'));
                if (!reason?.trim()) return;
                await post('imports/'+id+'/void',{void_reason:reason});
                await render(tab);
            };
            actions.detail=async id=>{
                const {batch,issues}=await get('imports/'+id);
                function page(start) {
                    const pages = (start>0 ? button('Anterior','offset',start-100) : '')+
                        (start+100<issues.length ? button('Siguiente','offset',start+100) : '');
                    $('section').innerHTML=summary(batch)+pages+
                        table(['Fila','Caso','Gestor','Incidencia','Acciones'],issues.slice(start,start+100).map(i=>[
                    i.row_num,esc(i.external_case_id),literalAgent(i.raw_agent_ref),badge(results[i.issue_code]),
                    i.resolved_at?badge('Resuelto'):batch.status==='committed'&&i.issue_code.startsWith('unmatched')?
                        button('Vincular','resolve',i.id):'—']));
                    $('section').scrollIntoView({block:'nearest'});
                }
                page(0);
                actions.offset=n=>page(Number(n));
                actions.resolve=async iid=>{
                    const number=prompt(window.panelText('Número de empleado'));
                    if (!number?.trim()) return;
                    await post('issues/'+iid+'/resolve',{staff_number:number});
                    const i=issues.findIndex(row=>row.id===iid);
                    issues[i].resolved_at=true;
                    page(Math.floor(i/100)*100);
                };
            };
        }
    }
    panel.querySelector('nav').onclick=e=>{if(e.target.dataset.id) run(()=>render(e.target.dataset.id));};
    team.onchange=()=>run(()=>render(active));
    await run(()=>render(shortcut?'rules':'clients'));
}

export function createPage(){ return {handlers:{},mount}; }
