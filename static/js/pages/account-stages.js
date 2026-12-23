import {downloadSheet,importDialog} from '../core/spreadsheet.js';
import {api} from '../core/api.js';
import {escapeHtml,formatDate} from '../core/format.js';
import {state,language} from '../core/state.js';

const esc=v=>escapeHtml(String(v??'')).replaceAll('"','&quot;');
const opt=(id,text)=>`<option translate="no" value="${esc(id)}">${esc(text)}</option>`;
const stamp=v=>v?formatDate(v):'—';
const table=(headers,rows)=>`<div class="case-scroll"><table><thead><tr>${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map(row=>'<tr>'+row.map(c=>`<td>${c}</td>`).join('')+'</tr>').join('')}</tbody></table></div>${rows.length?'':'<p>Sin datos</p>'}`;
const stageOptions=rows=>rows.map(r=>opt(r.id,r.code+' · '+r.name)).join('');

async function mount(host) {
    const teams=state.user.role==='admin'?(await api('/api/teams')).teams:[state.user];
    host.innerHTML=`<section class="case-panel stage-panel">
        <header><h1>Etapas de cuentas</h1><select aria-label="Equipo" ${teams.length<=1?'hidden':''}>
        ${teams.map(t=>opt(t.id,t.label||t.username)).join('')}</select></header>
        <nav><button data-tab="stages">Configurar etapas</button><button data-tab="accounts">Asignar cuentas</button></nav>
        <p role="alert"></p><article></article></section>`;
    const panel=host.querySelector('.stage-panel'), team=panel.querySelector('header select');
    const error=panel.querySelector('[role=alert]'), view=panel.querySelector('article');
    let tab='stages';
    const request=(path,body,method='POST')=>api('/api/cases/'+path+'?team_id='+team.value,body?{method,body}:{});
    async function run(fn) {
        if(panel.inert) return;
        panel.inert=true;
        error.textContent='';
        try { await fn(); }
        catch(e) { error.textContent=e.message; }
        finally { panel.inert=false; }
    }
    async function render() {
        view.replaceChildren();
        for(const b of panel.querySelectorAll('[data-tab]')) b.classList.toggle('selected',b.dataset.tab===tab);
        if(!team.value) {error.textContent='Seleccione un equipo';return;}
        const {stages}=await request('stages');
        if(tab==='stages') dictionary(stages);
        else assignments(stages,(await request('account-stages')).accounts);
    }
    function dictionary(stages) {
        view.innerHTML=`<form>
            <label>Código<input name="code" pattern="[A-Za-z0-9_.\\-]{1,32}" maxlength="32" required></label>
            <label>Nombre<input name="name" maxlength="100" required></label>
            <label>Orden<input name="sort_order" type="number" required value="0"></label>
            <button class="selected">Guardar</button><button type="reset">Cancelar</button></form>`+
            table(['Código','Nombre','Orden','Cuentas en uso','Estado','Acciones'],stages.map(r=>[
                esc(r.code),esc(r.name),r.sort_order,r.account_count,
                `<span data-ui>${r.is_active?'Activo':'Inactivo'}</span>`,
                `<button data-edit="${esc(r.id)}">Editar</button><button data-toggle="${esc(r.id)}">${r.is_active?'Desactivar':'Activar'}</button>`]));
        const form=view.querySelector('form'), f=form.elements;
        let editing=null;
        form.onreset=()=>{editing=null;f.code.disabled=false;};
        view.querySelectorAll('[data-edit]').forEach(b=>b.onclick=()=>{
            editing=b.dataset.edit;
            const r=stages.find(row=>row.id===editing);
            f.code.value=r.code;
            f.code.disabled=true;
            f.name.value=r.name;
            f.sort_order.value=r.sort_order;
            f.name.focus();
        });
        view.querySelectorAll('[data-toggle]').forEach(b=>b.onclick=()=>run(async()=>{
            const r=stages.find(row=>row.id===b.dataset.toggle);
            await request('stages/'+r.id,{is_active:!r.is_active},'PUT');
            await render();
        }));
        form.onsubmit=e=>{
            e.preventDefault();
            run(async()=>{
                const data={name:f.name.value,sort_order:Number(f.sort_order.value)};
                if(editing) await request('stages/'+editing,data,'PUT');
                else await request('stages',{...data,code:f.code.value});
                await render();
            });
        };
    }
    function assignments(stages,accounts) {
        view.innerHTML=`<form data-filter>
            <label>Etapa<select name="filter"><option value="">Todas</option><option value="SIN_ETAPA">Sin etapa</option>${stageOptions(stages)}</select></label>
            <label>Buscar<input type="search" name="q"></label></form>
            <div class="hire-actions"><button data-export>Exportar Excel</button>
            <button data-import>Importar Excel</button></div>
            <div data-rows></div>
            <form data-assign>
            <label>Nueva etapa<select required name="stage_id"><option value="">—</option>${stageOptions(stages.filter(s=>s.is_active))}
                <option value="clear">Quitar etapa</option></select></label>
            <label>Fecha de inicio (VE)<input name="effective_date" type="date"><small>En blanco para aplicar ahora</small></label>
            <label>Nota<input name="note" maxlength="500"></label>
            <button class="selected" disabled>Aplicar selección</button></form>
            <dialog><h2>Historial de etapas</h2><section></section><form method="dialog"><button>Cerrar</button></form></dialog>`;
        const filter=view.querySelector('[data-filter]'), target=view.querySelector('[data-rows]');
        const assign=view.querySelector('[data-assign]'), submit=assign.querySelector('button');
        const checked=()=>Array.from(target.querySelectorAll('[data-account]:checked'),el=>Number(el.value));
        function list() {
            const stage=filter.elements.filter.value, q=filter.elements.q.value.trim().toLowerCase();
            const rows=accounts.filter(a=>(!stage||stage===(a.stage_id||'SIN_ETAPA'))&&
                [a.username,a.full_name,a.staff_number,a.lead_name].some(v=>(v||'').toLowerCase().includes(q)));
            target.innerHTML=table(['<input type="checkbox" data-all aria-label="Seleccionar todo">','Usuario','Nombre','Número de empleado','Líder','Etapa','Desde','Acciones'],
                rows.map(a=>[`<input type="checkbox" data-account value="${a.account_id}" aria-label="${esc(a.username)}">`,
                    esc(a.username),esc(a.full_name),esc(a.staff_number),esc(a.lead_name),
                    a.stage_id?esc(a.stage_code+' · '+a.stage_name):'<span data-ui>Sin etapa</span>',stamp(a.started_at),
                    `<button data-history="${a.account_id}">Historial</button>`]));
            submit.disabled=true;
        }
        view.querySelector('[data-export]').onclick=()=>run(()=>{
            const params=new URLSearchParams({team_id:team.value,q:filter.elements.q.value,stage_id:filter.elements.filter.value});
            return downloadSheet('/api/cases/account-stages/export?'+params,'etapas_cuentas.xlsx');
        });
        view.querySelector('[data-import]').onclick=()=>importDialog(panel,{
            title:'Importar Excel',
            fields:`<p>Se reemplazará la etapa de cada cuenta incluida y se conservará el historial. Las demás cuentas no cambiarán.</p>
                <p>Una etapa vacía o SIN_ETAPA elimina la asignación actual. Máximo 2000 cuentas.</p>
                <label>Fecha de inicio (VE)<input type="date" name="effective_date"><small>En blanco para aplicar ahora</small></label>
                <label>Nota<input name="note" maxlength="500"></label>`,
            url:'/api/cases/account-stages/import?team_id='+team.value,
            summary:r=>language()==='zh'?`覆盖 ${r.updated} · 清空 ${r.cleared} · 未变 ${r.unchanged}`:
                `Actualizadas ${r.updated} · Eliminadas ${r.cleared} · Sin cambios ${r.unchanged}`,
            refresh:render
        });
        filter.onsubmit=e=>e.preventDefault();
        filter.oninput=list;
        target.onchange=e=>{
            const all=target.querySelector('[data-all]'), boxes=target.querySelectorAll('[data-account]');
            if(e.target===all) boxes.forEach(box=>box.checked=all.checked);
            const count=checked().length;
            all.checked=count>0&&count===boxes.length;
            all.indeterminate=count>0&&count<boxes.length;
            submit.disabled=!count;
        };
        target.onclick=e=>{
            const id=e.target.dataset.history;
            if(!id) return;
            run(async()=>{
                const {history}=await request('account-stages/'+id+'/history');
                const dialog=view.querySelector('dialog');
                dialog.querySelector('section').innerHTML=table(['Etapa','Desde','Hasta','Nota'],history.map(h=>[
                    esc(h.code+' · '+h.name),stamp(h.started_at),stamp(h.ended_at),esc(h.note)]));
                if(dialog.isConnected) dialog.showModal();
            });
        };
        assign.onsubmit=e=>{
            e.preventDefault();
            const data=Object.fromEntries(new FormData(assign));
            if(!data.effective_date) delete data.effective_date;
            if(data.stage_id==='clear') data.stage_id=null;
            data.account_ids=checked();
            if(data.account_ids.length) run(async()=>{
                await request('account-stages/assign',data);
                await render();
            });
        };
        list();
    }
    team.onchange=()=>run(render);
    panel.querySelector('nav').onclick=e=>{
        if(e.target.dataset.tab) run(()=>{tab=e.target.dataset.tab;return render();});
    };
    await run(render);
}

export function createPage(){return {handlers:{},mount};}
