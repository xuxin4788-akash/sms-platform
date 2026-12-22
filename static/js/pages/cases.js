import {api} from '../core/api.js';
import {escapeHtml} from '../core/format.js';
import {state} from '../core/state.js';

const esc = value => escapeHtml(String(value ?? '')).replaceAll('"','&quot;').replaceAll("'",'&#39;');
const templates = {
    import_mapping:{columns:{external_case_id:['Caso','Case ID']},skip_summary_rows:true},
    priority_scoring:{dpd_weights:{M0:1},amount_weights:{small:1,medium:2,large:3},no_touch_days_bonus:0,promise_overdue_bonus:0},
    bonus_tiers:{metric:'recovery_rate',buckets:{M0:[{min:0,max:10000,rate_bps:200,flat_bonus_micros:0}]}}
};
const kinds = {import_mapping:'Mapa de columnas',priority_scoring:'Prioridad',bonus_tiers:'Comisiones',
    repayment:'Pagos',assignment:'Asignaciones'};
const results = {unmatched_staff:'Sin gestor',unmatched_case:'Sin caso',invalid_row:'Fila inválida',
    active:'Asignado',matched:'Vinculado',duplicate:'Duplicado',committed:'Importado',voided:'Anulado'};
const pretty = obj => JSON.stringify(obj,null,2);
const button = (text,action,id='') => `<button type="button" data-action="${action}" data-id="${esc(id)}">${text}</button>`;
const options = rows => rows.map(r=>`<option translate="no" value="${esc(r.id)}">${esc(r.name)}</option>`).join('');
const table = (heads,rows) => `<div class="case-scroll"><table><thead><tr>${heads.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>'<tr>'+row.map(cell=>'<td>'+cell+'</td>').join('')+'</tr>').join('')}</tbody></table></div>`;
const badge = text => `<span class="badge" data-ui>${text}</span>`;
const summary = b => table(['Filas','Válidas','Duplicadas','Inválidas','Sin vincular','Total (micros)'],
    [[b.total_rows,b.valid_rows,b.duplicate_rows,b.error_rows,b.unmatched_rows,esc(b.total_amount_micros)]]);
const tabs = {clients:'Clientes',rules:'Reglas',upload:'Importar',history:'Lotes',
    priority:'Prioridad de cobro',performance:'Rendimiento y bonos'};

// Format integers directly, including BIGINT strings outside Number's safe range.
function fixed(value, digits) {
    const raw=BigInt(value).toString().padStart(digits+1,'0');
    const decimals=raw.slice(-digits).replace(/0+$/,'').padEnd(2,'0');
    return raw.slice(0,-digits)+'.'+decimals;
}
const money=value=>fixed(value,6);
const display=value=>esc(value||'—');
const staffName=r=>display([r.staff_number,r.staff_name].filter(Boolean).join(' · '));

function queueTable(data) {
    const rows=data.items.map(r=>{
        const b=r.score_breakdown;
        return [`<strong>${esc(r.priority_score)}</strong>`,esc(r.external_case_id),display(r.debtor_name),
            staffName(r),display(r.lead_name),display(r.bucket),esc(r.dpd),money(r.base_due_micros),
            money(r.paid_micros),money(r.remaining_micros),esc(b.dpd_score),esc(b.amount_score),
            r.no_touch_days+' / '+esc(b.no_touch_score),badge(r.promise_overdue?'Sí':'No')+' / '+esc(b.promise_overdue_score),
            esc(r.assigned_date),display(r.due_date),display(r.phone_tail)];
    });
    return table(['Puntuación','Caso','Deudor','Gestor','Líder','Tramo','DPD','Importe adeudado','Cobrado','Restante',
        'Puntos por tramo','Puntos por importe','Días sin contacto / puntos','Promesa vencida / puntos',
        'Asignación','Vencimiento','Últimos 10 dígitos'],rows)+
        `<nav>${data.page>1?button('Anterior','page',data.page-1):''}
        <span>${data.page} / ${Math.max(1,Math.ceil(data.total/data.per_page))}</span> · <span>Total</span> ${data.total}
        ${data.page*data.per_page<data.total?button('Siguiente','page',data.page+1):''}</nav>`;
}

function bonusTable(data,download) {
    const lead=data.group_by==='lead', s=data.summary;
    const metrics=r=>[r.assigned_count,money(r.assigned_amount_micros),r.collected_count,
        money(r.collected_amount_micros),fixed(r.recovery_rate_bps,2)+'%',money(r.bonus_micros)];
    const rows=data.items.flatMap(r=>{
        const name=lead?display(r.lead_name):staffName(r);
        return [[`<strong>${name}</strong>`,badge('Total'),...metrics(r)],
            ...r.buckets.map(b=>[name,display(b.bucket),...metrics(b)])];
    });
    rows.push([badge('Total'),'—',...metrics(s)]);
    return `<p><span>Sin vincular</span> ${s.unmatched_count} · <span>Importe sin vincular</span> ${money(s.unmatched_amount_micros)}</p>
        <a href="${esc(download)}" download>Exportar CSV</a>`+
        table([lead?'Líder':'Gestor','Tramo','Casos','Importe asignado','Pagos','Cobrado','Recuperación','Bono estimado'],rows);
}

async function analyticsView(view,tab,clients,rules,team,actions) {
    const queue=tab==='priority';
    const kind=queue?'priority_scoring':'bonus_tiers';
    view.innerHTML=`<form>
        <label>Cliente<select name="client_id" required>${options(clients)}</select></label>
        <label>Desde<input name="date_from" type="date"></label>
        <label>Hasta<input name="date_to" type="date"></label>
        <label>Tramo<input name="bucket" maxlength="120"></label>
        ${queue?`<label>Gestor<select name="staff_profile_id"><option value="">Todos</option></select></label>
            <label>Solo pendientes<input type="checkbox" name="only_open" checked></label>`
            :`<label>Agrupar por<select name="group_by"><option value="staff">Gestor</option><option value="lead">Líder</option></select></label>`}
        <label>Regla<select name="rule_version_id"></select></label>
        <button class="selected">Consultar</button></form><section aria-live="polite"></section>`;
    const form=view.querySelector('form'), f=form.elements, results=view.querySelector('section');
    function versions() {
        const choices=rules.filter(r=>r.kind===kind&&(!r.client_id||r.client_id===f.client_id.value));
        f.rule_version_id.innerHTML='<option value="">Regla activa</option>'+options(
            choices.map(r=>({...r,name:r.name+' · v'+r.version})));
    }
    versions();
    f.client_id.onchange=versions;
    let revision=0;
    form.oninput=()=>{revision++;results.replaceChildren();};
    async function query(page) {
        const current=revision;
        const params=new URLSearchParams(new FormData(form));
        params.set('team_id',team);
        if(queue) {
            params.set('only_open',f.only_open.checked?'1':'0');
            params.set('page',page);
        }
        const data=await api('/api/cases/'+tab+'?'+params);
        if(current!==revision) return;
        for(const k of ['date_from','date_to']) {
            f[k].value=data[k];
            params.set(k,data[k]);
        }
        if(queue) {
            const selected=f.staff_profile_id.value;
            f.staff_profile_id.innerHTML='<option value="">Todos</option>'+options(
                data.staff.map(r=>({id:r.id,name:[r.number,r.full_name].filter(Boolean).join(' · ')})));
            f.staff_profile_id.value=selected;
        }
        if(data.rule) params.set('rule_version_id',data.rule.id);
        const info=data.rule?`<span translate="no">${esc(data.rule.name)} · v${data.rule.version}</span>`:
            '<span>'+(queue?'Configure una regla de prioridad':'Sin regla de bonos activa')+'</span>';
        const currency=clients.find(c=>c.id===f.client_id.value).currency;
        results.innerHTML=`<p>${info} · ${esc(currency)}</p>`+(data.items.length?'':'<p>Sin datos</p>')+
            (queue?queueTable(data):bonusTable(data,'/api/cases/performance/export?'+params));
    }
    actions.save=()=>query(1);
    actions.page=query;
    if(clients.length) await query(1);
    else results.textContent='Sin datos';
}

async function mount(host) {
    const teams = state.user.role==='admin' ? (await api('/api/teams')).teams : [state.user];
    host.innerHTML = `<section class="case-panel"><header><h1>Importación de cartera</h1>
        <select aria-label="Equipo" ${teams.length<=1?'hidden':''}>${options(teams.map(t=>({id:t.id,name:t.label||t.username})))}</select></header>
        <nav>${Object.entries(tabs).map(([key,t])=>button(t,'tab',key)).join('')}</nav>
        <p role="alert"></p><article></article></section>`;
    const panel=host.querySelector('.case-panel'), team=panel.querySelector('select'), alert=panel.querySelector('[role=alert]');
    let active='clients', busy=false;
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
        const post=(path,body={},method='POST')=>api(base+path+suffix,{method,body});
        const $=selector=>view.querySelector(selector);
        const {clients}=await get('clients');
        const clientName=id=>esc(clients.find(c=>c.id===id)?.name);
        const actions={};
        view.onclick=e=>{
            const b=e.target.closest('button[data-action]');
            if (b) run(()=>actions[b.dataset.action](b.dataset.id,b));
        };
        view.onsubmit=e=>{
            e.preventDefault();
            run(()=>actions.save(Object.fromEntries(new FormData(e.target))));
        };
        if (tab==='priority'||tab==='performance') {
            await analyticsView(view,tab,clients,(await get('rules')).rules,team.value,actions);
        } else if (tab==='clients') {
            view.innerHTML=`<form><label>Código<input name="code" required maxlength="120"></label>
                <label>Cliente<input name="name" required maxlength="120"></label>
                <label>País<input name="country" placeholder="MX" required pattern="[A-Za-z]{2}"></label>
                <label>Moneda<input name="currency" placeholder="MXN" required pattern="[A-Za-z]{3}"></label>
                <button class="selected">Crear cliente</button></form>`+
                table(['Código','Cliente','País','Moneda','Estado','Acciones'],clients.map(c=>[
                    esc(c.code),esc(c.name),esc(c.country),esc(c.currency),badge(c.is_active?'Activo':'Inactivo'),
                    button(c.is_active?'Desactivar':'Activar','toggle',c.id)]));
            actions.save=async data=>{await post('clients',data); await render(tab);};
            actions.toggle=async id=>{
                await post('clients/'+id,{is_active:!clients.find(c=>c.id===id).is_active},'PUT');
                await render(tab);
            };
        } else if (tab==='rules') {
            const {rules}=await get('rules');
            view.innerHTML=`<form><label>Cliente<select name="client_id"><option value="">Todo el equipo</option>${options(clients)}</select></label>
                <label>Tipo<select name="kind">${Object.keys(templates).map(k=>`<option value="${k}">${kinds[k]}</option>`).join('')}</select></label>
                <label>Nombre<input name="name" required maxlength="120"></label>
                <textarea name="spec" translate="no" spellcheck="false" rows="12" required></textarea>
                <textarea name="sample" translate="no" rows="3" hidden></textarea>
                ${button('Formatear JSON','format')}<button class="selected">Guardar nueva versión</button>
                <output aria-live="polite"></output></form>`+
                table(['Cliente','Tipo','Nombre','Versión','Estado','Acciones'],rules.map(r=>[
                    r.client_id?clientName(r.client_id):badge('Todo el equipo'),badge(kinds[r.kind]),esc(r.name),
                    r.version,r.is_active?badge('Activo'):'—',button('Ver','view',r.id)+(r.is_active?'':button('Activar','activate',r.id))]));
            const f=$('form').elements;
            let timer,revision=0;
            function check() {
                const n=++revision;
                clearTimeout(timer);
                $('output').textContent='…';
                timer=setTimeout(async()=>{
                    try {
                        const body={kind:f.kind.value,spec:f.spec.value};
                        if (!f.sample.hidden) body.sample=JSON.parse(f.sample.value);
                        const r=await post('rules/validate',body);
                        if (n===revision) $('output').innerHTML= r.bonus_micros==null?'Regla válida':
                            '<span>Comisión simulada (micros)</span> '+esc(r.bonus_micros);
                    } catch { if (n===revision) $('output').textContent='Revise la regla o la muestra'; }
                },350);
            }
            function edit(kind, spec) {
                f.kind.value=kind;
                f.spec.value=pretty(spec);
                f.sample.hidden=kind!=='bonus_tiers';
                f.sample.value=pretty({bucket:Object.keys(spec.buckets||{})[0],recovery_rate_bps:500,collected_amount_micros:1000000});
                check();
            }
            f.kind.onchange=()=>edit(f.kind.value,templates[f.kind.value]);
            f.spec.oninput=f.sample.oninput=check;
            actions.format=()=>{f.spec.value=pretty(JSON.parse(f.spec.value));check();};
            actions.view=id=>{
                const r=rules.find(x=>x.id===id);
                f.client_id.value=r.client_id||'';
                f.name.value=r.name;
                edit(r.kind,JSON.parse(r.spec_json));
                f.spec.focus();
            };
            actions.save=async data=>{delete data.sample;await post('rules',data);await render(tab);};
            actions.activate=async id=>{await post('rules/'+id+'/activate');await render(tab);};
            edit('import_mapping',draft?.mapping||templates.import_mapping);
            if (draft) f.client_id.value=draft.cid;
        } else if (tab==='upload') {
            const {rules}=await get('rules');
            view.innerHTML=`<form><label>Cliente<select required name="client_id">${options(clients.filter(c=>c.is_active))}</select></label>
                <label>Tipo<select name="kind"><option value="assignment">Asignaciones</option><option value="repayment">Pagos</option></select></label>
                <label>Fecha de negocio (VE)<input type="date" name="business_date"></label>
                <label>Mapa de columnas<select name="rule_version_id"></select></label>
                <label class="drop">Arrastre un archivo CSV o XLSX (10 MB máx.)<input type="file" required name="file" accept=".csv,.xlsx"></label>
                <button class="selected">Vista previa</button></form><section></section>`;
            const form=$('form'), f=form.elements, result=$('section');
            let revision=0;
            function clear(){revision++;result.replaceChildren();}
            form.oninput=clear;
            f.client_id.onchange=()=>{
                clear();
                f.rule_version_id.innerHTML='<option value="">Regla activa o detección automática</option>'+
                    options(rules.filter(r=>r.kind==='import_mapping'&&(!r.client_id||r.client_id===f.client_id.value))
                        .map(r=>({id:r.id,name:r.name+' · v'+r.version+(r.is_active?' ✓':'')})));
            };
            f.client_id.onchange();
            $('.drop').ondragover=e=>e.preventDefault();
            $('.drop').ondrop=e=>{e.preventDefault();clear();f.file.files=e.dataTransfer.files;};
            actions.save=async()=>{
                clear();
                const seq=revision,data=new FormData(form);
                if (!data.get('rule_version_id')) data.delete('rule_version_id');
                const p=await post('imports/preview',data);
                if (seq!==revision) return;
                result.innerHTML=summary(p)+'<h3>Mapa de columnas</h3><pre>'+esc(pretty(p.mapping))+'</pre>'+
                    button('Guardar mapa como regla','draft')+
                    table(['Fila','Caso','Fecha','Moneda','Monto (micros)','Estado'],p.preview.map(r=>[
                        r.row_num,esc(r.external_case_id),esc(r.assigned_date||r.paid_date_ve),esc(r.currency),
                        esc(r.paid_amount_micros??r.total_due_micros??r.principal_micros),badge(results[r.result])]))+
                    button('Confirmar importación','commit');
                actions.draft=()=>render('rules',{cid:data.get('client_id'),mapping:p.mapping});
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
                    i.row_num,esc(i.external_case_id),esc(i.raw_agent_ref),badge(results[i.issue_code]),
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
    await run(()=>render('clients'));
}

export function createPage(){ return {handlers:{},mount}; }
