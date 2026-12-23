import {api} from '../core/api.js';
import {state,language} from '../core/state.js';
import {escapeHtml} from '../core/format.js';
import {downloadSheet} from '../core/spreadsheet.js';
import {units,decimal} from './intervals.js';

const esc=v=>escapeHtml(String(v??'')).replaceAll('"','&quot;').replaceAll("'",'&#39;');
const money=n=>decimal(n,6);
function bound(metric,n){
    if(n==null)return '';
    if(metric==='collected_amount')return money(n);
    if(metric==='collected_count')return String(n);
    return decimal(n,2)+'%';
}
const days=n=>decimal(BigInt(n)*5n,1);
const statuses={draft:'Borrador',verified:'Verificado',paid:'Pagado'};
const actions={verify:'Verificar',pay:'Marcar como pagado',reopen:'Volver a borrador'};
const rulings={pending:'Pendiente',none:'Sin descuento · 100%',half:'Medio día · 50%',full:'Descuento total · 0%'};
const metrics={collected_amount:'Cobrado',collected_count:'Pagos',amount_recovery_rate:'Recuperación (%)',count_recovery_rate:'Recup. cant. (%)',recovery_rate:'Recuperación (%)'};
const cycles={weekly:'Semanal',semimonthly:'Quincenal'};
const countries={ve:'VE · USDT',bo:'BO · BOB'};
const option=(key,text)=>`<option value="${esc(key)}">${esc(text)}</option>`;
const options=map=>Object.entries(map).map(([k,v])=>option(k,v)).join('');
const select=(name,title,map)=>`<label><span>${title}</span><select name="${name}" required>${options(map)}</select></label>`;
const btn=(key,title,primary=false)=>`<button type="button" data-op="${key}" class="${primary?'selected':''}">${title}</button>`;
const label=(title,input)=>`<label><span>${title}</span>${input}</label>`;
const amount=(key,title,n=0)=>label(title,`<input name="${key}" inputmode="decimal" required value="${money(n)}">`);
const table=(heads,rows)=>`<div class="case-scroll"><table><thead><tr>${heads.map(x=>'<th>'+x+'</th>').join('')}</tr></thead>
    <tbody>${rows.map(r=>'<tr>'+r.map(v=>'<td>'+v+'</td>').join('')+'</tr>').join('')}</tbody></table></div>`;
const post=(url,body={})=>api(url,{method:'POST',body});
const status=e=>`<span class="badge ${e.status}">${statuses[e.status]}</span>`;
const choice=(v,choices)=>Object.entries(choices).map(([k,t])=>`<option value="${k}" ${v===k?'selected':''} ${k==='pending'?'disabled':''}>${t}</option>`).join('');
const fields=['base_total_micros','bonus_total_micros','allowance_micros','deduction_micros','net_total_micros'];
const titles=['Base acumulada','Bonos diarios','Adicional','Descuento','Neto'];
const totals=e=>fields.map((key,i)=>i===4?`<strong>${money(e[key])} ${e.currency}</strong>`:money(e[key]));
const error=root=>root.querySelector('[role=alert]');
function dialog(root,title,body,submit,saveButton=true){
    const d=document.createElement('dialog');
    d.className='pay-dialog case-panel';
    d.innerHTML=`<header><h2>${title}</h2>${btn('close','Cerrar')}</header><form>${body}
       ${submit&&saveButton?'<button class="selected" type="submit">Guardar</button>':''}</form><p role="alert"></p>`;
    root.append(d);
    const f=d.querySelector('form');
    let busy=false;
    d.querySelector('[data-op=close]').onclick=()=>{if(!busy)d.close();};
    d.oncancel=e=>{if(busy)e.preventDefault();};
    d.onclose=()=>d.remove();
    d.onsubmit=async ev=>{
        ev.preventDefault();
        if(!submit||busy)return;
        busy=true;
        error(d).textContent='';
        const data=Object.fromEntries(new FormData(f));
        f.querySelectorAll('button').forEach(b=>b.disabled=true);
        try{await submit(data,ev.submitter?.value);d.close();}
        catch(e){error(d).textContent=e.message;}
        finally{busy=false;f.querySelectorAll('button').forEach(b=>b.disabled=false);}
    };
    d.showModal();
    return f;
}

function hits(day){
    return day.bonus_detail.map(h=>`<details><summary>${esc(h.client_code)} · ${esc(h.stage)} · ${money(h.bonus_micros)} ${h.currency}</summary>
        <span>${metrics[h.metric]}</span> · ${esc(h.tier.min_op)} ${bound(h.metric,h.tier.min)} ${esc(h.tier.max_op)} ${bound(h.metric,h.tier.max)}
        <br><span>Cobrado</span> ${money(h.collected_amount_micros)} ${esc(h.from_currency)} · ${h.collected_count}
        <br>${decimal(h.recovery_rate_bps,2)}% · ${decimal(h.count_recovery_rate_bps,2)}%
        <br>${decimal(h.tier.rate_bps,2)}% · <span>Bono por pago</span> ${money(h.tier.per_case_bonus_micros??0)} · <span>Bono fijo</span> ${money(h.tier.flat_bonus_micros)}
        <br>${money(h.commission_raw)} × ${h.fx_rate_micros?money(h.fx_rate_micros):'—'} + ${money(h.fixed_micros)}
        ${h.missing_fx?'<b class="pay-warn">'+esc(h.missing_pair)+'</b>':''}</details>`).join('');
}

function details(root,{entry:e,items},manage){
    const edit=manage&&e.status==='draft';
    const rows=items.map(d=>[esc(d.work_date_ve),esc(d.account_username)||'—',[d.client_code,d.stage_code].map(esc).join(' · '),
        money(d.rate_micros),d.unbound_today?esc(d.unbind_time_ve)+' '+(edit?
        `<select name="${d.work_date_ve}">${choice(d.unbind_ruling,rulings)}</select>`:`<span>${rulings[d.unbind_ruling]}</span>`):'—',
        `<b data-base>${money(d.base_micros)}</b>`,money(d.bonus_micros)+hits(d)]);
    const info=`<p>${esc(e.number)} · ${esc(e.full_name)} · Binance ID ${esc(e.binance_id)||'—'} · ${status(e)}</p>`;
    const body=info+table(['Fecha','Cuenta','Cliente · Etapa','Base diaria','Desvinculación','Base','Bono'],rows)+
        table(titles,[totals(e)])+
        (edit?amount('allowance','Adicional',e.allowance_micros)+amount('deduction','Descuento',e.deduction_micros)+
        label('Nota',`<textarea name="note" maxlength="500">${esc(e.note)}</textarea>`)+
        '<label><span>Neto</span><output></output></label><button type="submit" class="selected">Guardar</button><button value="verify">Guardar y verificar</button>':'')+
        (manage&&!edit?`<p>${esc(e.note)}</p>`:'')+
        (manage&&e.status==='verified'?'<button value="pay">Marcar como pagado</button><button value="reopen">Volver a borrador</button>':'');
    const f=dialog(root,esc(e.period_key)+' · '+e.currency,body,manage&&e.status!=='paid'?async(data,action)=>{
        if(action==='pay'&&!confirmPay())throw Error('Cancelado');
        if(edit){
            const decisions=items.filter(d=>d.unbound_today&&data[d.work_date_ve]!=='pending'&&data[d.work_date_ve]!==d.unbind_ruling)
                .map(d=>({work_date_ve:d.work_date_ve,unbind_ruling:data[d.work_date_ve]}));
            await api(manage.url('entries/'+e.id),{method:'PUT',body:
                `{"rulings":${JSON.stringify(decisions)},"note":${JSON.stringify(data.note)},"allowance_micros":${units(data.allowance,6)},"deduction_micros":${units(data.deduction,6)}}`});
        }
        try{if(action)await post(manage.url('entries/status'),{entry_ids:[e.id],action});}
        finally{await manage.refresh();}
    }:null,false);
    if(!edit)return;
    f.oninput=()=>{
        const output=f.querySelector('output');
        try{
            let net=BigInt(e.bonus_total_micros)+BigInt(units(f.elements.allowance.value,6))-BigInt(units(f.elements.deduction.value,6));
            const cells=f.querySelectorAll('[data-base]');
            items.forEach((d,i)=>{
                const decision=f.elements.namedItem(d.work_date_ve)?.value;
                const v=BigInt(d.rate_micros);
                const base=decision==='half'?v/2n:decision==='full'?0n:v;
                cells[i].textContent=money(base);
                net+=base;
            });
            output.textContent=money(net<0n?0n:net)+' '+e.currency;
        }catch{output.textContent='—';}
    };
    f.oninput();
}

export async function personal(root){
    const url='/api/staff-portal/payroll';
    const {entries}=await api(url);
    root.classList.add('case-panel','payroll');
    root.innerHTML='<h2>Mis recibos de pago</h2>'+table(['Período','Estado','Neto',''],entries.map(e=>[
        esc(e.period_key)+' · '+esc(e.date_from)+' – '+esc(e.date_to),status(e),money(e.net_total_micros)+' '+e.currency,btn(e.id,'Detalle diario')]))+'<p role="alert"></p>';
    root.onclick=async ev=>{
        const key=ev.target.closest('[data-op]')?.dataset.op;
        if(!key||ev.target.closest('dialog'))return;
        try{details(root,await api(url+'/'+key));}catch(e){error(root).textContent=e.message;}
    };
}

const confirmPay=()=>confirm(language()==='zh'?'确认标记为已发放？此操作不可撤销。':'¿Marcar como pagado? Esta acción es irreversible.');
async function mount(host){
    const viewer=state.user;
    const teams=state.user.role==='admin'?(await api('/api/teams')).teams:[state.user];
    if(state.currentPage!=='payroll'||viewer!==state.user)return;
    host.innerHTML=`<section class="case-panel payroll"><header><h1>Nómina y bonos</h1>
        <select aria-label="Equipo" data-team ${teams.length<=1?'hidden':''}>${teams.map(t=>option(t.id,t.label||t.username)).join('')}</select></header>
        <article><form data-periods>${select('cycle','Ciclo',cycles)}<select name="period"></select>
        ${btn('new','Nuevo período',true)}${btn('recalc','Recalcular borradores')}${btn('rates','Bases diarias')}${btn('fx','Tipos de cambio')}${btn('export','Exportar nómina .xlsx')}</form></article>
        <p role="alert"></p><div data-kpis></div>
        <article data-main hidden><nav>${btn('employees','Nómina por empleado',true)}${btn('groups','Por líder y país')}</nav>
        <form data-filter><input type="search" placeholder="Código, nombre o Binance ID" name="q">
        ${select('country','País',{'':'Todos',...countries})}${select('lead_id','Líder',{'':'Todos'})}
        ${select('status','Estado',{'':'Todos',...statuses})}<label><input type="checkbox" name="pending_unbind" value="1"><span>Solo desvinculaciones pendientes</span></label>
        </form><div data-actions>${Object.entries(actions).map(([k,v])=>btn(k,v)).join('')}</div><div data-grid></div></article></section>`;
    const root=host.firstElementChild, $=s=>root.querySelector(s), team=$('[data-team]'), period=$('[name=period]'),cycle=$('[name=cycle]'),filters=$('[data-filter]');
    const url=p=>'/api/payroll/'+p+'?team_id='+team.value;
    const path=()=> 'periods/'+period.value;
    const query=()=>new URLSearchParams(new FormData(filters));
    let grouped=false,revision=0;
    async function run(fn){
        error(root).textContent='';
        try{await fn();}catch(e){error(root).textContent=e.message;}
    }
    async function refresh(){
        const rev=++revision;
        const valid=!!period.value;
        $('[data-main]').hidden=!valid;
        $('[data-op=recalc]').disabled=!valid;
        $('[data-op=export]').disabled=!valid;
        $('[data-kpis]').replaceChildren();
        $('[data-grid]').replaceChildren();
        if(!valid)return;
        const data=await api(url(path())+'&'+query());
        if(rev!==revision||!root.isConnected)return;
        const {ve_usdt:v,bo_bob:b}=data.summary;
        const kpi=(name,value,sub)=>`<section><small>${name}</small><strong>${value}</strong><span>${sub}</span></section>`;
        $('[data-kpis]').innerHTML=kpi('Neto VE',money(v.net_total_micros),'USDT')+kpi('Neto BO',money(b.net_total_micros),'BOB')+
            kpi('Desvinculaciones pendientes',v.pending_unbind_count+b.pending_unbind_count,'')+
            kpi('Progreso de revisión',(v.verified+b.verified+v.paid+b.paid)+' / '+(v.count+b.count),
            `<span>Sin Binance ID</span> ${v.missing_binance+b.missing_binance} · <span>Falta tipo de cambio</span> ${v.missing_fx+b.missing_fx}`);
        const lead=filters.elements.lead_id,prev=lead.value;
        lead.innerHTML=options({'':'Todos',...data.leaders});
        lead.value=prev;
        $('[data-actions]').hidden=grouped;
        $('[data-grid]').innerHTML=grouped?table(['Líder','País','Personas',...titles],data.groups.map(e=>
            [esc(e.lead_name),countries[e.country],e.count,...totals(e)])):
            table(['','Empleado','País','Líder','Días',...titles,'Nota','Binance ID','Estado',''],data.entries.map(e=>[
                `<input type="checkbox" data-id="${esc(e.id)}" ${e.status==='paid'?'disabled':''}>`,
                esc(e.number)+' · '+esc(e.full_name)+(e.resigned&&e.status!=='paid'?'<b class="pay-warn">Baja pendiente de pago</b>':''),
                countries[e.country],esc(e.lead_name),days(e.payable_days_halves)+(e.pending_unbind_count?`<b class="pay-warn"><span>Pendiente</span> ${e.pending_unbind_count}</b>`:''),
                ...totals(e),esc(e.note),e.binance_id?btn('copy',esc(e.binance_id)):'<b class="pay-warn">Sin Binance ID</b>',
                status(e)+(e.missing_fx?'<b class="pay-warn">Falta tipo de cambio</b>':''),btn('details','Detalle diario / Decidir')]));
    }
    async function load(chosen){
        const rev=++revision;
        filters.reset();
        period.replaceChildren();
        $('[data-main]').hidden=true;
        $('[data-kpis]').replaceChildren();
        $('[data-op=export]').hidden=true;
        root.querySelectorAll('[data-op=new],[data-op=rates],[data-op=fx]').forEach(b=>b.disabled=!team.value);
        $('[data-op=recalc]').disabled=true;
        if(!team.value)return;
        const data=await api(url('periods'));
        if(rev!==revision)return;
        $('[data-op=export]').hidden=!data.can_export;
        period.innerHTML=data.periods.filter(p=>p.cycle_type===cycle.value).map(p=>option(p.id,p.period_key+' · '+p.date_from+' – '+p.date_to)).join('');
        if(chosen)period.value=chosen;
        await refresh();
    }
    async function config(kind){
        const target=team.value;
        const fx=kind==='fx',endpoint=fx?'fx-rates':'rates';
        const {rates}=await api(url(endpoint));
        const fields=fx?select('from_currency','Origen',{MXN:'MXN',PEN:'PEN',COP:'COP',USD:'USD'})+
            select('to_currency','Destino',{USDT:'USDT',BOB:'BOB'})+amount('rate','Tipo de cambio',1000000):
            select('stage_id','Cliente · Etapa',Object.fromEntries((await api('/api/cases/stages?team_id='+team.value)).stages
                .map(s=>[s.id,[s.client_code,s.code,s.name].filter(Boolean).join(' · ')])))+
            select('country','País',countries)+label('Desde','<input name="effective_from" type="date" required>')+amount('rate','Base diaria');
        if(!root.isConnected||team.value!==target)return;
        const rows=rates.map(r=>fx?[r.from_currency,r.to_currency,money(r.rate_micros)]:
            [esc(r.client_code)+' · '+esc(r.stage_code),countries[r.country],r.effective_from,money(r.daily_base_micros)]);
        dialog(root,fx?'Tipos de cambio':'Bases diarias',fields+table(fx?['Origen','Destino','Tipo de cambio']:['Cliente · Etapa','País','Desde','Base diaria'],rows),
            async data=>{
                const {rate,...rest}=data;
                await post(url(endpoint),JSON.stringify(rest).slice(0,-1)+`,"${fx?'rate_micros':'daily_base_micros'}":${units(rate,6)}}`);
            });
    }
    root.onclick=ev=>{
        const b=ev.target.closest('[data-op]');
        if(!b||ev.target.closest('dialog')||b.disabled)return;
        run(async()=>{
            const k=b.dataset.op;
            if(k==='new')return dialog(root,'Nuevo período',label('Desde','<input name="date_from" type="date" required>')+label('Hasta','<input name="date_to" type="date" required>'),
                async data=>load((await post(url('periods'),{...data,cycle_type:cycle.value})).id));
            if(k==='rates'||k==='fx'){
                b.disabled=true;
                try{await config(k);}finally{b.disabled=false;}
                return;
            }
            if(k==='export')return downloadSheet(url(path()+'/export')+'&'+query(),'nomina.xlsx');
            if(k==='copy')return navigator.clipboard.writeText(b.textContent);
            if(k==='details'){
                const id=b.closest('tr').querySelector('[data-id]').dataset.id;
                const rev=revision,detail=await api(url('entries/'+id));
                if(rev===revision&&root.isConnected)details(root,detail,{url,refresh});
                return;
            }
            if(k==='employees'||k==='groups'){
                grouped=k==='groups';
                for(const tab of root.querySelectorAll('nav button'))tab.classList.toggle('selected',tab===b);
                return refresh();
            }
            if(k==='recalc')await post(url(path()+'/recalculate'));
            else {
                const ids=[...root.querySelectorAll('[data-id]:checked')].map(el=>el.dataset.id);
                if(!ids.length||k==='pay'&&!confirmPay())return;
                await post(url('entries/status'),{action:k,entry_ids:ids});
            }
            await refresh();
        });
    };
    team.onchange=cycle.onchange=()=>run(()=>load());
    period.onchange=()=>run(refresh);
    filters.onsubmit=e=>e.preventDefault();
    $('[data-periods]').onsubmit=e=>e.preventDefault();
    let timer;
    filters.oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>run(refresh),220);};
    await load();
}
export function createPage(){return {handlers:{},mount};}
