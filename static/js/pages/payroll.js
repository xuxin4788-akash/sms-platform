import {api} from '../core/api.js';
import {state,language} from '../core/state.js';
import {escapeHtml} from '../core/format.js';
import {downloadSheet,importDialog} from '../core/spreadsheet.js';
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
const rulings={pending:'Por confirmar',none:'Sin descuento · 100%',half:'Media jornada · ausencia con base ajustable',full:'Ausencia (sin pago)'};
const metrics={collected_amount:'Cobrado',collected_count:'Pagos',amount_recovery_rate:'Recuperación (%)',count_recovery_rate:'Recup. cant. (%)'};
const payModes={points:'Por puntos',protected:'Protección por días'};
const baseLabel=cycle=>cycle==='weekly'?'Base semanal':'Base mensual';
const literal=v=>`<span translate="no">${esc(v)}</span>`;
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
const choice=(v,choices)=>Object.entries(choices).map(([k,t])=>`<option value="${k}" ${v===k?'selected':''} ${k==='pending'?'disabled':''}>${t}</option>`).join('');
const fields=['base_total_micros','bonus_total_micros','rank_total_micros','allowance_total_micros','deduction_total_micros','net_total_micros'];
const titles=['Base acumulada','Bonos diarios','Bono Rank','Adicional','Descuento','Neto'];
const excess=e=>e.deduction_excess_micros>0?
    `<div class="text-danger"><span>Descuento excedente</span> · ${money(e.deduction_excess_micros)} ${e.currency}</div>`:'';
const totals=e=>fields.map((key,i)=>key==='net_total_micros'?`<strong>${money(e[key])} ${e.currency}</strong>`+excess(e):money(e[key]));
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

const stageTitle=(client,stage)=>[client,stage].filter(Boolean).map(esc).join(' · ')||'—';
function hits(day){
    return day.bonus_detail.map(h=>{
        const limits=['min','max'].filter(k=>h.tier[k]!=null).map(k=>
            esc(h.tier[k+'_op'])+' '+bound(h.metric,h.tier[k])+(h.metric==='collected_amount'?' '+esc(h.client_currency):'')
        ).join(' · ');
        return `<details><summary>${stageTitle(h.client_code,h.stage)} · ${money(h.bonus_micros)} ${esc(h.currency)}</summary>
            <span>${metrics[h.metric]}</span> ${limits}
            <br><span>Cobrado</span> ${money(h.collected_amount_micros)} ${esc(h.client_currency)} · <span>Pagos</span> ${h.collected_count}
            <br><span>Recuperación (%)</span> ${decimal(h.recovery_rate_bps,2)}% · <span>Recup. cant. (%)</span> ${decimal(h.count_recovery_rate_bps,2)}%</details>`;
    }).join('');
}

const periodControls=()=>`<form data-periods>${select('cycle','Ciclo',cycles)}
    ${label('Período','<select name="period"></select>')}${btn('current','Período actual')}${btn('previous','Período anterior')}</form>`;
function picker(root,load){
    const form=root.querySelector('[data-periods]'), {cycle,period}=form.elements;
    form.onsubmit=e=>e.preventDefault();
    cycle.onchange=()=>load(true);
    period.onchange=()=>load(false);
    for(const [i,key] of ['current','previous'].entries()){
        form.querySelector('[data-op='+key+']').onclick=()=>{if(period.selectedIndex!==i){period.selectedIndex=i;load(false);}};
    }
    return {
        cycle:()=>cycle.value,
        query:()=>new URLSearchParams(new FormData(form)),
        show(list){
            const selected=period.value;
            period.innerHTML=list.map(p=>option(p.period_key,p.period_key+' · '+p.date_from+' – '+p.date_to)).join('');
            if(list.some(p=>p.period_key===selected))period.value=selected;
        }
    };
}

const attendance={present:'Presente',off:'Libre',absent:'Falta'};
const ranks={'':'Sin premio',top1:'Top1 · Externo',top2:'Top2 · Interno'};
const performanceCell=(d,fn)=>d.performance.map(r=>`<div>${stageTitle(r.client_code,r.stage)} · ${fn(r)}</div>`).join('')||'—';
export function displayedRate(row){
    const byCount=row.metric==='count_recovery_rate'||(Number(row.assigned_amount_micros)===0&&row.assigned_count>0);
    return byCount?row.count_recovery_rate_bps:row.recovery_rate_bps;
}
export function rankLabel(row){
    if(row.external_candidate===true)return 'Top1 · Todos los equipos';
    if(row.internal_candidate&&row.external_candidate===false)return 'Top2 · Equipo';
    return row.internal_candidate||row.candidate?'Primer puesto':'';
}
export const halfBase=day=>BigInt(day.custom_base_micros??(BigInt(day.rate_micros)/2n));
export const rankBase=day=>day.rank_base_micros??day.rank_bonus_micros;
function dailyView({entry:e,items},manage=false,today){
    const rows=items.map(d=>{
        const decision=manage?`<select data-day="${d.work_date_ve}">${choice(d.unbind_ruling,rulings)}</select>${d.unbind_ruling==='half'?btn('half-'+d.work_date_ve,'Editar base'):''}`:
            `<span>${rulings[d.unbind_ruling]}</span>`;
        const changes=d.adjustments.map(a=>`<div>${a.kind==='allowance'?'+':'−'}${money(a.amount_micros)} ${esc(a.currency)}
            <span translate="no">${esc(a.reason)}</span> ${manage?btn('void-'+a.id,'Anular'):''}</div>`).join('');
        const basic=[esc(d.work_date_ve)+(d.holiday_multiplier===2?' <mark>Feriado ×2</mark>':''),attendance[d.attendance],money(d.base_micros),
            d.unbound_today?(manage?esc(d.unbind_time_ve)+' ':'')+decision:'—',
            money(d.bonus_micros)+(manage?hits(d):''),`<span>${ranks[d.rank_type]}</span> · ${money(d.rank_bonus_micros)}`,changes||'—'];
        if(!manage)return basic;
        const controls=d.work_date_ve<=today?btn('mark-'+d.work_date_ve,'Editar día')+
            ['top1','top2',''].map(k=>btn('rank-'+d.work_date_ve+'-'+k,k?ranks[k]:'Quitar premio')).join(''):'';
        return [...basic,days(d.acta_halves),money(d.tl_bonus_micros),controls,
            esc(d.account_username)||'—',stageTitle(d.client_code,d.stage_code),money(d.rate_micros),
            performanceCell(d,r=>r.assigned_count),performanceCell(d,r=>r.collected_count),
            performanceCell(d,r=>decimal(displayedRate(r),2)+'%'),
            performanceCell(d,r=>money(r.collected_amount_micros)+' '+esc(r.client_currency)+(rankLabel(r)?' <strong>'+rankLabel(r)+'</strong> · <span>'+esc(metrics[r.rank_metric])+'</span>':''))];
    });
    const heads=['Fecha','Asistencia','Base','Desvinculación','Bono','Bono Rank','Ajustes'];
    if(manage)heads.push('ACTA','Bono TL','Acciones','Cuenta','Cliente · Etapa','Base diaria','Asignaciones','Pagos','Recuperación (%)','Cobrado');
    return `<p>${esc(e.number)} · ${esc(e.full_name)} · Binance ID ${esc(e.binance_id)||'—'} · ${esc(e.currency)}</p>`+
        table(titles,[totals(e)])+table(heads,rows);
}

// Serialize validated integer tokens without rounding large micros in Number.
function saveExact(path,body,values){
    const tokens=Object.entries(values).map(([k,v])=>JSON.stringify(k)+':'+units(v,6));
    return api(path,{method:'PUT',body:JSON.stringify(body).slice(0,-1)+','+tokens.join(',')+'}'});
}

export async function personal(root){
    root.classList.add('case-panel','payroll');
    root.innerHTML='<h2>Mi detalle de salarios y bonos</h2>'+periodControls()+'<p role="alert"></p><div data-days></div>';
    const pickerUI=picker(root,load), days=root.querySelector('[data-days]');
    let revision=0;
    async function load(reset){
        const rev=++revision;
        days.replaceChildren();
        error(root).textContent='';
        try{
            const query=pickerUI.query();
            if(reset)query.delete('period');
            const data=await api('/api/staff-portal/payroll?'+query);
            if(rev!==revision||!root.isConnected)return;
            pickerUI.show(data.periods);
            days.innerHTML=dailyView(data);
        }catch(e){if(rev===revision)error(root).textContent=e.message;}
    }
    await load(true);
}

function detailDialog(root,data,url,refresh,today){
    const pid=data.entry.profile_id;
    const dates=Object.fromEntries(data.items.filter(d=>d.work_date_ve<=today).map(d=>[d.work_date_ve,d.work_date_ve]));
    const add=Object.keys(dates).length?select('work_date_ve','Fecha',dates)+
        select('kind','Ajuste',{allowance:'Adicional',deduction:'Descuento'})+amount('amount','Importe')+
        label('Motivo','<input name="reason" required maxlength="200" pattern=".*\\S.*">')+
        '<button type="submit" class="selected">Agregar ajuste</button>':'';
    const form=dialog(root,esc(data.period.period_key)+' · '+data.entry.currency,
        '<div data-days>'+dailyView(data,true,today)+'</div>'+add,null,false);
    const d=form.closest('dialog'), content=form.querySelector('[data-days]');
    d.oncancel=e=>{if(form.inert)e.preventDefault();};
    d.querySelector('[data-op=close]').onclick=()=>{if(!form.inert)d.close();};
    async function mutate(fn){
        if(form.inert)return;
        form.inert=true;
        error(d).textContent='';
        try{
            await fn();
            await refresh();
            const next=await api(url('employees/'+encodeURIComponent(pid)+'/days'));
            data=next;
            content.innerHTML=dailyView(next,true,today);
        }catch(e){error(d).textContent=e.message;}
        finally{form.inert=false;}
    }
    function halfDialog(day){
        dialog(root,esc(day.work_date_ve)+' · '+esc(data.entry.currency),
            amount('custom','Base por media jornada',halfBase(day))+'<small>0 – '+money(day.rate_micros)+'</small>',async v=>{
                if(BigInt(units(v.custom,6))>BigInt(day.rate_micros))throw Error('Número inválido');
                await saveExact(url('rulings'),{profile_id:pid,work_date_ve:day.work_date_ve,ruling:'half'},
                    {custom_base_micros:v.custom});
                await mutate(async()=>{});
            });
    }
    form.onchange=e=>{
        const field=e.target;
        if(!field.dataset.day)return;
        if(field.value==='half'){
            const day=data.items.find(i=>i.work_date_ve===field.dataset.day);
            field.value=day.unbind_ruling;
            return halfDialog(day);
        }
        mutate(async()=>{
            try{
                await api(url('rulings'),{method:'PUT',body:{profile_id:pid,work_date_ve:field.dataset.day,ruling:field.value}});
            }catch(e){field.value=data.items.find(i=>i.work_date_ve===field.dataset.day).unbind_ruling;throw e;}
        });
    };
    form.onclick=e=>{
        const key=e.target.closest('[data-op]')?.dataset.op;
        if(key?.startsWith('half-'))return halfDialog(data.items.find(i=>i.work_date_ve===key.slice(5)));
        if(key?.startsWith('rank-')){
            const work_date_ve=key.slice(5,15), rank_type=key.slice(16);
            mutate(()=>api(url('marks'),{method:'PUT',body:{profile_id:pid,work_date_ve,rank_type}}));
        }
        if(key?.startsWith('mark-')){
            const day=data.items.find(d=>d.work_date_ve===key.slice(5));
            const edit=dialog(root,day.work_date_ve+' · '+data.entry.currency,
                select('attendance','Asistencia',attendance)+select('rank_type','Bono Rank',ranks)+
                amount('bonus','Importe (×1)',rankBase(day))+
                label('ACTA',`<input type="number" required min="0" step="0.5" name="acta" value="${days(day.acta_halves)}">`)+
                '<span>Cuentas</span> '+day.account_count,async v=>{
                    await saveExact(url('marks'),{profile_id:pid,work_date_ve:day.work_date_ve,attendance:v.attendance,
                        rank_type:v.rank_type,acta_halves:Number(v.acta)*2},{rank_bonus_micros:v.bonus});
                    await mutate(async()=>{});
                });
            edit.elements.attendance.value=day.attendance;
            const rank=edit.elements.rank_type;
            rank.value=day.rank_type;
            rank.onchange=()=>edit.elements.bonus.value=money(day[rank.value+'_micros']||0);
        }
        if(key?.startsWith('void-')&&confirm(language()==='zh'?'确认作废这笔调整？':'¿Anular este ajuste?')){
            mutate(()=>post(url('adjustments/'+key.slice(5)+'/void')));
        }
    };
    form.onsubmit=e=>{
        e.preventDefault();
        mutate(async()=>{
            const {amount,...values}=Object.fromEntries(new FormData(form));
            const json=JSON.stringify({...values,profile_id:pid});
            await post(url('adjustments'),json.slice(0,-1)+`,"amount_micros":${units(amount,6)}}`);
            form.elements.reason.value='';
            form.elements.amount.value='0';
        });
    };
}

// Keep all money exact even when the API sends large micros as decimal strings.
export function filterReport(data,{country,lead_id,q='',pending_unbind}){
    const query=q.trim().toLowerCase();
    const entries=[], groups=new Map();
    const empty=cc=>({
        country:cc,currency:cc==='ve'?'USDT':'BOB',count:0,pending_unbind_count:0,missing_binance:0,
        ...Object.fromEntries(fields.map(k=>[k,0n]))
    });
    const byCountry={ve:empty('ve'),bo:empty('bo')};
    const configs=new Map((data.groups||[]).map(g=>[(g.lead_id||0)+'/'+g.country,g]));
    for(const e of data.entries){
        const cc=e.country, lead=String(e.lead_id||0);
        if(country&&cc!==country||lead_id&&lead!==lead_id)continue;
        if(pending_unbind==='1'&&!e.pending_unbind_count)continue;
        if(query&&![e.number,e.full_name,e.binance_id].some(v=>String(v??'').toLowerCase().includes(query)))continue;
        entries.push(e);
        const key=lead+'/'+cc;
        if(!groups.has(key))groups.set(key,{...empty(cc),lead_id:e.lead_id,lead_name:e.lead_name});
        const group=groups.get(key);
        for(const k of ['actual_points_hundredths','tl_bonus_micros','acta_halves'])
            group[k]=(group[k]||0n)+BigInt(e[k]??0);
        for(const t of [group,byCountry[cc]]){
            t.count++;
            if(!e.binance_id)t.missing_binance++;
            t.pending_unbind_count+=e.pending_unbind_count;
            for(const k of fields)t[k]+=BigInt(e[k]??0);
        }
    }
    if(!query&&pending_unbind!=='1'){
        for(const [key,g] of configs){
            if(g.count!==0||country&&country!==g.country||lead_id&&lead_id!==String(g.lead_id))continue;
            groups.set(key,{...empty(g.country),lead_id:g.lead_id,lead_name:g.lead_name,
                actual_points_hundredths:0n,tl_bonus_micros:0n,acta_halves:0n});
        }
    }
    for(const [key,g] of groups){
        const config=configs.get(key);
        const denominator=BigInt(config?.points_denominator_hundredths??config?.period_points_target_hundredths??0);
        Object.assign(g,{
            pay_mode:config?.pay_mode,missing_config:config?.missing_config,
            period_base_days:config?.period_base_days,lead_worked_days_halves:config?.lead_worked_days_halves,
            period_points_target_hundredths:BigInt(config?.period_points_target_hundredths??0),
            points_denominator_hundredths:denominator
        });
        g.points_salary_micros=g.pay_mode==='protected'?BigInt(config.points_salary_micros):
            denominator?BigInt(config.period_base_micros)*g.actual_points_hundredths/denominator:0n;
        g.lead_total_micros=g.points_salary_micros+g.tl_bonus_micros;
    }
    return {...data,entries,groups:[...groups.values()],summary:{ve_usdt:byCountry.ve,bo_bob:byCountry.bo}};
}

async function mount(host){
    const viewer=state.user;
    const teams=viewer.role==='admin'?(await api('/api/teams')).teams:[viewer];
    if(state.currentPage!=='payroll'||viewer!==state.user)return;
    host.innerHTML=`<section class="case-panel payroll"><header><h1>Nómina y bonos</h1>
        <select aria-label="Equipo" data-team ${teams.length<=1?'hidden':''}>${teams.map(t=>option(t.id,t.label||t.username)).join('')}</select>
        ${btn('bonus-rules','Reglas de bonos')}${btn('rates','Bases diarias')}${btn('settings','Premios y puntos')}${btn('configs','Salario de líderes')}${btn('export','Exportar .xlsx')}</header>
        <article>${periodControls()}</article><p role="alert"></p><div data-kpis></div>
        <article data-main hidden><nav>${btn('employees','Nómina por empleado',true)}${btn('groups','Por líder y país')}</nav>
        <form data-filter><input type="search" placeholder="Código, nombre o Binance ID" name="q">
        ${select('country','País',{'':'Todos',...countries})}${select('lead_id','Líder',{'':'Todos'})}
        <label><input type="checkbox" name="pending_unbind" value="1"><span>Solo desvinculaciones pendientes</span></label>
        </form><div data-grid></div></article></section>`;
    const root=host.firstElementChild, $=s=>root.querySelector(s), team=$('[data-team]'),filters=$('[data-filter]');
    const pickerUI=picker(root,load);
    const url=p=>'/api/payroll/'+p+'?team_id='+team.value+'&'+pickerUI.query();
    const filtered=p=>url(p)+'&'+new URLSearchParams(new FormData(filters));
    let grouped=false,revision=0,today,source,report;
    function draw(){
        if(!source)return;
        report=filterReport(source,Object.fromEntries(new FormData(filters)));
        const card=(name,value,href)=>`<section>${href?`<a href="${href}">${name}</a>`:`<span>${name}</span>`}<strong>${value}</strong></section>`;
        const {ve_usdt:v,bo_bob:b}=report.summary;
        $('[data-kpis]').innerHTML=card('Neto VE',money(v.net_total_micros)+' USDT')+
            card('Neto BO',money(b.net_total_micros)+' BOB')+
            card('Desvinculaciones pendientes',v.pending_unbind_count+b.pending_unbind_count)+
            card('Pagos sin empleado',report.hints.unmatched_count,'#/case-imports')+
            card('Pagos sin etapa',report.hints.unassigned_stage_count,'#/users');
        $('[data-op=groups]').classList.toggle('selected',grouped);
        $('[data-op=employees]').classList.toggle('selected',!grouped);
        $('[data-grid]').innerHTML=grouped?
            table(['Líder','País','Personas',...titles,'ACTA','Modo de pago','Puntos','Meta del período',
                'Días trabajados / base','Base del líder','Bono TL','Total líder',''],
                report.groups.map((e,i)=>[literal(e.lead_name),countries[e.country],e.count,...totals(e),days(e.acta_halves),
                    payModes[e.pay_mode]||'Sin configurar',decimal(e.actual_points_hundredths,2),
                    e.period_points_target_hundredths?decimal(e.period_points_target_hundredths,2):'—',
                    e.pay_mode==='protected'?days(e.lead_worked_days_halves)+' / '+e.period_base_days:'—',
                    money(e.points_salary_micros),money(e.tl_bonus_micros),money(e.lead_total_micros)+' '+e.currency,
                    e.lead_id?btn('attendance-'+i,'Asistencia'):'—'])):
            table(['Código','Nombre','Líder','País','Binance ID','Días',...titles,'ACTA','Desvinculaciones pendientes',''],
                report.entries.map((e,i)=>[esc(e.number),esc(e.full_name)+(e.resigned?'<small> · <span>Exempleado</span></small>':''),
                    literal(e.lead_name),countries[e.country],e.binance_id?`<button type="button" data-copy>${esc(e.binance_id)}</button>`:'—',
                    days(e.payable_days_halves),...totals(e),days(e.acta_halves),e.pending_unbind_count,btn('details-'+i,'Detalle diario')]));
    }
    async function load(reset=false){
        const rev=++revision;
        error(root).textContent='';
        $('[data-op=export]').hidden=true;
        $('[data-grid]').replaceChildren();
        $('[data-kpis]').replaceChildren();
        source=report=null;
        $('[data-op=rates]').disabled=true;
        if(!team.value)return;
        try{
            if(reset){
                const res=await api('/api/payroll/periods?team_id='+team.value+'&cycle='+pickerUI.cycle());
                if(rev!==revision)return;
                pickerUI.show(res.periods);
                today=res.today;
            }
            const data=await api(url('report'));
            if(rev!==revision||!root.isConnected)return;
            source=data;
            $('[data-op=rates]').disabled=false;
            const lead=filters.elements.lead_id, value=lead.value;
            lead.innerHTML=options({'':'Todos',...data.leaders});
            for(const opt of lead.options)if(opt.value)opt.setAttribute('translate','no');
            lead.value=value in data.leaders?value:'';
            $('[data-main]').hidden=false;
            $('[data-op=export]').hidden=!data.can_export;
            draw();
        }catch(e){if(rev===revision)error(root).textContent=e.message;}
    }
    async function configRates(){
        const rev=revision;
        const {rates}=await api(url('rates'));
        const catalog=await api('/api/cases/stages?team_id='+team.value);
        if(rev!==revision||!root.isConnected)return;
        const fields=select('stage_id','Cliente · Etapa',Object.fromEntries(catalog.stages.filter(s=>s.is_active&&s.client_active)
            .map(s=>[s.id,[s.client_code,s.code].filter(Boolean).join(' · ')])))+
            select('country','País',countries)+label('Desde',`<input name="effective_from" type="date" value="${today}" required>`)+amount('rate','Base diaria');
        const rows=rates.map(r=>[stageTitle(r.client_code,r.stage_code),countries[r.country],r.effective_from,money(r.daily_base_micros)]);
        const form=dialog(root,'Bases diarias',fields+btn('import','Importar bases')+
            table(['Cliente · Etapa','País','Desde','Base diaria'],rows),async data=>{
                const {rate,...rest}=data;
                await post(url('rates'),JSON.stringify(rest).slice(0,-1)+`,"daily_base_micros":${units(rate,6)}}`);
                await load();
            });
        form.querySelector('[data-op=import]').onclick=()=>importDialog(root,{
            title:'Importar bases',fields:report.can_export?'<button type="button" data-template>Descargar plantilla</button>':'',
            template:report.can_export?()=>downloadSheet(url('rates/template'),'bases.xlsx'):null,
            url:url('rates/import'),summary:r=>String(r.updated),
            refresh:async()=>{form.closest('dialog').close();await load();}
        });
    }
    async function leadAttendance(group){
        const rev=revision, lead_id=group.lead_id;
        const path=url('leads/'+lead_id+'/days')+'&country='+group.country;
        const {items}=await api(path);
        if(rev!==revision||!root.isConnected)return;
        const rows=items.map(d=>[esc(d.work_date_ve),d.payable?'✓':'—',
            `<select data-lead-day="${esc(d.work_date_ve)}" aria-label="${esc(d.work_date_ve)}" ${d.editable?'':'disabled'}>
             ${choice(d.attendance,{...attendance,half:'Medio día'})}</select>`]);
        const form=dialog(root,'Asistencia del líder',
            `<strong translate="no">${esc(group.lead_name)} · ${countries[group.country]}</strong>
            <p>La asistencia se comparte entre países. Los cambios se guardan al seleccionar.</p>`+
            table(['Fecha (VE)','En protección','Asistencia'],rows));
        const modal=form.closest('dialog'), close=modal.querySelector('[data-op=close]');
        const editable=[...form.querySelectorAll('select:enabled')];
        modal.oncancel=e=>{if(close.disabled)e.preventDefault();};
        form.onchange=async ({target})=>{
            const day=items.find(d=>d.work_date_ve===target.dataset.leadDay);
            if(!day?.editable||close.disabled)return;
            close.disabled=true;
            editable.forEach(s=>s.disabled=true);
            error(modal).textContent='';
            try{
                await api(url('lead-marks'),{method:'PUT',body:{lead_id,work_date_ve:day.work_date_ve,attendance:target.value}});
                day.attendance=target.value;
                await load();
            }catch(e){
                target.value=day.attendance;
                error(modal).textContent=e.message;
            }finally{
                close.disabled=false;
                editable.forEach(s=>s.disabled=false);
            }
        };
    }
    async function configure(lead){
        const rev=revision, path=url(lead?'lead-configs':'stage-settings');
        const data=await api(path);
        const stages=lead?[]:(await api('/api/cases/stages?team_id='+team.value)).stages;
        if(rev!==revision||!root.isConnected)return;
        const points=label(lead?'Meta diaria':'Puntos', '<input name="points" type="number" min="0" step="0.01" required value="0">');
        const catalog=Object.fromEntries(stages.filter(s=>s.is_active&&s.client_active).map(s=>[s.id,s.client_code+' · '+s.code]));
        const leaders=data.leaders||{};
        const controls=select('country','País',countries)+points;
        const body=lead?select('lead_id','Líder',leaders)+select('cycle_type','Ciclo',cycles)+select('pay_mode','Modo de pago',payModes)+
            label('Desde',`<input type="date" required name="effective_from" value="${today}">`)+controls+
            amount('base',baseLabel(pickerUI.cycle()))+
            '<p>La base mensual se prorratea según los días naturales del mes.</p>'+
            table(['Líder','País','Ciclo','Desde','Modo de pago','Meta diaria','Base'],
                data.configs.map(r=>[literal(leaders[r.lead_id]||source.leaders[r.lead_id]||'—'),countries[r.country],
                    cycles[r.cycle_type],esc(r.effective_from),payModes[r.pay_mode],
                    r.pay_mode==='protected'?'—':decimal(r.daily_points_target_hundredths,2),
                    '<span>'+baseLabel(r.cycle_type)+'</span> · '+money(r.period_base_micros)])):
            select('stage_id','Cliente · Etapa',catalog)+controls+amount('first','Top1 · Externo')+amount('second','Top2 · Interno');
        const f=dialog(root,lead?'Salario de líderes':'Premios y puntos',body,async v=>{
            const {country,stage_id,cycle_type,effective_from}=v;
            const n=v.pay_mode==='protected'?0:Number(units(v.points,2));
            if(lead)await saveExact(path,{country,cycle_type,effective_from,pay_mode:v.pay_mode,lead_id:Number(v.lead_id),daily_points_target_hundredths:n},
                {period_base_micros:v.base});
            else await saveExact(path,{country,stage_id,points_weight_hundredths:n},{top1_micros:v.first,top2_micros:v.second});
            await load();
        });
        if(lead){
            const {points,cycle_type,pay_mode,base,lead_id}=f.elements;
            for(const opt of lead_id.options)opt.setAttribute('translate','no');
            points.min='0.01';
            cycle_type.value=pickerUI.cycle();
            cycle_type.onchange=()=>{base.closest('label').querySelector('span').textContent=window.panelText(baseLabel(cycle_type.value));};
            pay_mode.onchange=()=>{
                points.disabled=pay_mode.value==='protected';
                if(points.disabled)points.value='';
            };
            return;
        }
        const sync=()=>{
            const r=data.settings.find(r=>r.stage_id===f.elements.stage_id.value&&r.country===f.elements.country.value);
            f.elements.points.value=decimal(r?.points_weight_hundredths??0,2);
            f.elements.first.value=money(r?.top1_micros??0);
            f.elements.second.value=money(r?.top2_micros??0);
        };
        f.elements.country.onchange=f.elements.stage_id.onchange=sync;
        sync();
    }
    root.onclick=async ev=>{
        const button=ev.target.closest('button');
        if(!button||button.closest('dialog,form'))return;
        const k=button.dataset.op, rev=revision;
        try{
            if(button.hasAttribute('data-copy'))await navigator.clipboard.writeText(button.textContent);
            if(report&&(k==='groups'||k==='employees')){grouped=k==='groups';draw();}
            if(report&&k?.startsWith('attendance-'))await leadAttendance(report.groups[Number(k.slice(11))]);
            if(report&&(k==='configs'||k==='settings'))await configure(k==='configs');
            if(k==='bonus-rules')location.hash='#/case-imports?tab=rules&team='+team.value;
            if(k==='rates')await configRates();
            if(k==='export')await downloadSheet(filtered('export'),'nomina_'+report.period.period_key+'.xlsx');
            if(k?.startsWith('details-')){
                const id=report.entries[Number(k.slice(8))].profile_id;
                const data=await api(url('employees/'+encodeURIComponent(id)+'/days'));
                if(rev===revision&&root.isConnected)detailDialog(root,data,url,load,today);
            }
        }catch(e){error(root).textContent=e.message;}
    };
    team.onchange=()=>{
        filters.reset();
        filters.elements.lead_id.innerHTML=option('','Todos');
        $('[data-main]').hidden=true;
        load(true);
    };
    filters.onsubmit=e=>e.preventDefault();
    filters.oninput=draw;
    await load(true);
}
export function createPage(){return {handlers:{},mount};}
