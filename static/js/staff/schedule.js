import {api} from '../core/api.js';
import {smsText as t} from '../core/i18n.js';
import {escapeHtml} from '../core/format.js';

const url='/api/staff/schedule';
const esc=v=>escapeHtml(String(v??''));
const label=es=>t(es,window.panelLabels[es]||es);
const status=v=>v==='duty'?label('Turno'):v==='absent'?label('Ausencia'):v==='off'?label('Descanso'):t('Sin horario','漏填');
const weekDay=i=>t(['Lu','Ma','Mi','Ju','Vi','Sá','Do'][i],'周'+'一二三四五六日'[i]);
const shifted=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);

export async function schedule(area,team,lead,badge){
    const host=document.createElement('section');
    host.className='weekly';
    area.replaceChildren(host);
    let seq=0,filter='',busy=false;
    async function load(week,draft){
        const id=++seq, params=new URLSearchParams();
        if(team)params.set('team_id',team);
        if(week)params.set('week',week);
        host.textContent=t('Cargando…','加载中…');
        try{
            const data=await api(url+'?'+params);
            if(host.isConnected&&seq===id)render(data,draft);
        }catch(e){if(id===seq)host.textContent=e.message;}
    }
    function render(data,draft){
        const {dates,requests,people,progress,counts}=data;
        const editable=lead?data.direct:dates[6]>=data.today, changes=new Map(draft);
        const current=dates.includes(data.today);
        const canRequest=day=>current&&day>=data.today;
        const pending=requests.filter(r=>r.status==='pending');
        if(badge)badge.textContent=pending.length;
        const key=(p,i)=>p.id+':'+dates[i];
        const waiting=new Set(pending.map(r=>r.profile_id+':'+r.work_date_ve));
        const labels={pending:t('Pendiente','待审'),approved:t('Aprobada','已批准'),
            rejected:t('Rechazada','已驳回'),canceled:t('Cancelada','已撤回')};
        const legend=[['duty-worked','Trabajó'],['duty-bound','Turno · Entrada pendiente'],
            ['duty-absent','Ausencia en turno'],['absent','Ausencia'],['off','Descanso'],['waiting','En revisión']];
        function heading(day,i){
            const today=day===data.today, absent=data.absent_counts?.[i];
            return `<th${today?' class="today-col"':''}>${today?t('Hoy','今日')+' · ':''}${weekDay(i)} · ${esc(day.slice(5))}
                ${lead?'':`<br>${label('En turno')} ${counts[i]}`}
                ${!lead&&absent>0?`<br><b class="absent-count">${label('Ausentes')} ${absent}</b>`:''}</th>`;
        }
        host.innerHTML=`<div class="hire-actions"><button data-move="-7">← ${t('Anterior','上周')}</button>
            <button data-current-week>${label('Esta semana')}</button>
            <strong>${esc(data.week)} — ${esc(dates[6])} · VE</strong>
            <button data-move="7">${t('Siguiente','下周')} →</button></div>
            <p class="window">${data.transition?t('Transición hasta el 01/01/2027','过渡期至 2027-01-01')+' · ':''}
            ${!lead?t('Edición desde hoy','可直接编辑今日及以后排班'):data.direct?t('Edición directa para líderes','组长可直接编辑'):t('Semana cerrada · Cambios con aprobación','已锁定 · 调班需审批')}</p>
            <p role="alert"></p>
            ${editable?`<div class="hire-actions"><button data-copy-week>${t('Copiar semana anterior','套用上周')}</button>
            <button data-default>${t('Turno de lunes a sábado','周一至周六全员值班')}</button>
            <button class="primary" data-save-week>${t('Guardar horario','保存排班')}</button></div>`:
            lead?`<button data-fill>${t('Solicitar turnos faltantes','批量补报漏填值班')}</button>`:''}
            ${lead?'':`<h3>${t('Progreso por líder · días cubiertos','各组长排班进度 · 已排人日')}</h3>
            <div class="hire-actions"><select data-filter><option value="">${t('Todos los líderes','全部组长')}</option>
            ${progress.map(l=>`<option translate="no" value="${Number(l.id)}">${esc(l.username)}</option>`).join('')}</select>
            ${progress.map(l=>`<span translate="no">${esc(l.username)} · ${l.filled}/${l.total}</span>`).join('')}</div>`}
            <div class="weekly-legend">
                ${legend.map(([cls,text])=>`<span data-state="${cls}">${label(text)}</span>`).join('')}
                ${dates[0]<=data.today?`<label><input type="checkbox" data-absent-only> ${label('Solo ausentes')}</label>`:''}
            </div>
            <div class="table-container"><table><thead><tr><th>${t('Empleado','员工')}</th>
            ${dates.map(heading).join('')}
            </tr></thead><tbody></tbody></table></div>
            <h3>${lead?t('Mis solicitudes','我的申请'):t('Solicitudes pendientes','待审申请')} · ${pending.length}</h3>
            ${requests.map((r,i)=>`<article><b translate="no">${esc(r.username)} · ${esc(r.number)} · ${esc(r.work_date_ve)}</b>
            ${status(r.previous_status)} → ${status(r.requested_status)} · ${labels[r.status]}
            <p translate="no">${esc(r.reason)} ${esc(r.review_note)}</p>
            ${r.status!=='pending'?'':lead?`<button data-cancel-duty="${i}">${t('Retirar','撤回')}</button>`:
            `<button data-approve-duty="${i}">${t('Aprobar','批准')}</button>
            <button data-reject-duty="${i}">${t('Rechazar','驳回')}</button>`}</article>`).join('')}`;
        const $=s=>host.querySelector(s);
        const error=$('[role=alert]');
        async function submit(path,body,method='POST'){
            if(busy)return;
            busy=host.inert=true;
            try{
                await api(url+path,{method,body:method==='PUT'&&team?{...body,team_id:Number(team)}:body});
                if(host.isConnected)await load(data.week);
            }catch(e){error.textContent=e.message;}
            finally{host.inert=busy=false;}
        }
        function reason(title,action,items,r){
            if(items&&!items.length){error.textContent=t('Sin cambios','没有待提交变更');return;}
            const d=document.createElement('dialog');
            d.className='hire';
            d.innerHTML=`<form><h3>${esc(title)}</h3>
                ${items?`<select name="status"><option value="duty">${status('duty')}</option><option value="off">${status('off')}</option><option value="absent">${status('absent')}</option></select>`:''}
                <label>${items?t('Motivo','原因'):t('Nota','备注')}<textarea name="note" maxlength="500" ${items?'required':''}></textarea></label>
                <button type="button">${t('Cancelar','取消')}</button><button class="primary">${t('Confirmar','确认')}</button></form>`;
            host.append(d);
            d.onclose=()=>d.remove();
            d.querySelector('button').onclick=()=>d.close();
            if(items)d.querySelector('select').value=items[0].status;
            d.querySelector('form').onsubmit=e=>{
                e.preventDefault();
                const fields=e.target.elements, note=fields.note.value.trim();
                if(items&&!note)return;
                d.close();
                if(items)submit('/requests',{items:items.map(x=>({...x,status:fields.status.value})),reason:note});
                else submit('/requests/'+encodeURIComponent(r.id)+'/review',{action,review_note:note});
            };
            d.showModal();
        }
        async function quickBind(p,action,title){
            if(busy)return;
            busy=host.inert=true;
            error.textContent='';
            try{
                const roster=await api('/api/staff?team='+data.team_id);
                if(!host.isConnected)return;
                if(!roster.accounts.length){
                    error.textContent=label('No hay cuentas libres');
                    error.scrollIntoView({block:'nearest'});
                    return;
                }
                const d=document.createElement('dialog');
                d.className='hire';
                d.innerHTML=`<form><h3 translate="no">${esc(p.number)} · ${esc(p.full_name)}</h3>
                    <label>${t('Cuenta','工作账号')}<select required translate="no"></select></label>
                    <p role="alert"></p><button type="button">${t('Cancelar','取消')}</button>
                    <button class="primary">${esc(title)}</button></form>`;
                const select=d.querySelector('select');
                select.add(new Option(t('Elegir cuenta','选择账户'),''));
                for(const a of roster.accounts)select.add(new Option(a.username,a.id));
                d.querySelector('button').onclick=()=>d.close();
                d.onclose=()=>d.remove();
                d.oncancel=e=>{if(busy)e.preventDefault();};
                d.querySelector('form').onsubmit=async e=>{
                    e.preventDefault();
                    if(busy)return;
                    busy=d.inert=true;
                    try{
                        await api('/api/staff',{method:'POST',body:{team:data.team_id,profile:p.id,
                            account:Number(select.value),action}});
                        d.close();
                        if(host.isConnected)await load(data.week,changes);
                    }catch(err){d.querySelector('[role=alert]').textContent=err.message;}
                    finally{busy=d.inert=false;}
                };
                host.append(d);
                host.inert=false;
                d.showModal();
            }catch(err){error.textContent=err.message;}
            finally{busy=host.inert=false;}
        }
        const only=$('[data-absent-only]');
        const todayIndex=dates.indexOf(data.today);
        function paint(){
            const body=$('tbody');
            body.replaceChildren();
            for(const p of people){
                if(filter&&String(p.lead_id)!==filter)continue;
                if(only?.checked&&!p.days?.some((info,i)=>info?.state==='absent'&&(!current||i===todayIndex)))continue;
                const row=body.insertRow(), name=row.insertCell();
                name.translate=false;
                name.textContent=p.number+' · '+p.full_name;
                dates.forEach((day,i)=>{
                    const cell=row.insertCell(), k=key(p,i), v=changes.get(k)?.status||p.statuses[i];
                    const wait=waiting.has(k);
                    const info=!wait&&!changes.has(k)&&v==='duty'?p.days?.[i]:null;
                    cell.className=wait?'waiting':info?'duty-'+info.state:v||'missing';
                    const b=document.createElement('button');
                    b.textContent=status(v)+(wait?' · '+labels.pending:'');
                    if(info?.state==='absent'){
                        b.textContent=day!==data.today?label('No trabajó'):
                            label(info.reason==='unbound'?'Sin cuenta vinculada':'Sin entrada');
                    }
                    if(info?.accounts.length){
                        const accounts=document.createElement('small');
                        accounts.className='duty-accounts';
                        accounts.translate=false;
                        accounts.textContent=info.accounts.join('\n');
                        b.append(accounts);
                    }
                    b.disabled=lead?(wait||(!editable&&!canRequest(day))):day<data.today;
                    b.onclick=()=>{
                        const item={profile_id:p.id,work_date_ve:day,status:v==='duty'?'off':v==='off'?'absent':'duty'};
                        if(!editable)return reason(p.number+' · '+day,null,[item]);
                        changes.set(k,item);
                        paint();
                    };
                    cell.append(b);
                    if(day===data.today && info && info.active_count<2){
                        const request=lead && info.active_count===1;
                        const quick=document.createElement('button');
                        quick.dataset.quickBind='';
                        quick.disabled=request && info.pending_bind;
                        quick.textContent=info.active_count===0?t('Vincular','绑定账号'):
                            label(!lead?'+ 2.ª cuenta':quick.disabled?'2.ª pendiente':'Solicitar 2.ª cuenta');
                        quick.onclick=e=>{
                            e.stopPropagation();
                            quickBind(p,request?'request_bind':'bind',quick.textContent);
                        };
                        cell.append(quick);
                    }
                });
            }
        }
        function bulk(fn){
            const result=[];
            for(const p of people)dates.forEach((day,i)=>{
                const v=fn(p,i);
                if(v&&(lead?!waiting.has(key(p,i)):day>=data.today&&(!filter||String(p.lead_id)===filter))){
                    const item={profile_id:p.id,work_date_ve:day,status:v};
                    if(editable)changes.set(key(p,i),item);
                    result.push(item);
                }
            });
            paint();
            return result;
        }
        if(editable){
            $('[data-copy-week]').onclick=()=>bulk((p,i)=>p.previous[i]);
            $('[data-default]').onclick=()=>bulk((p,i)=>i===6?'off':'duty');
            $('[data-save-week]').onclick=()=>{
                if(!changes.size){error.textContent=t('Sin cambios','没有待提交变更');return;}
                submit('',{items:[...changes.values()]},'PUT');
            };
        }else if(lead){
            $('[data-fill]').hidden=!current;
            $('[data-fill]').onclick=()=>reason(t('Completar semana','补报本周'),null,bulk((p,i)=>canRequest(dates[i])&&!p.statuses[i]&&'duty'));
        }
        if(!lead){
            $('[data-filter]').value=filter;
            $('[data-filter]').onchange=e=>{filter=e.target.value;paint();};
        }
        if(only)only.onchange=paint;
        $('[data-current-week]').onclick=()=>load(null);
        for(const b of host.querySelectorAll('[data-move]'))b.onclick=()=>load(shifted(data.week,Number(b.dataset.move)));
        for(const b of host.querySelectorAll('article button'))b.onclick=()=>{
            const r=requests[Number(Object.values(b.dataset)[0])];
            if(lead)submit('/requests/'+encodeURIComponent(r.id)+'/cancel',{});
            else reason(b.textContent+' · '+r.number+' · '+r.work_date_ve,b.hasAttribute('data-approve-duty')?'approve':'reject',null,r);
        };
        paint();
    }
    await load(lead?null:'next');
}
