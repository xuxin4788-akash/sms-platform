import {insights} from './insights.js';
import {api} from '../core/api.js';
import {state} from '../core/state.js';
import {formatDate,escapeHtml} from '../core/format.js';
import {names,countryField} from './application.js';
import {activity} from './activity.js';
import {preview} from './preview.js';

const stages={hr_review:'Revisión de RR. HH.',training_review:'Ingreso a capacitación',in_training:'En capacitación',
    lead_review:'Decisión del equipo',final_review:'Aprobación final',confirmed:'Contratado',rejected:'Descartado'};
const actions={edit_dates:'Corrección de fechas',apply:'Postulación',create:'Registro manual',edit:'Edición',hr_approve:'Enviar a capacitación',
    training_confirm:'Asignar código de capacitación',training_pass:'Aprobar capacitación',retrain:'Repetir capacitación',
    lead_approve:'Asignar líder y contratar',return_to_training:'Devolver a capacitación',return_to_hr:'Devolver a RR. HH.',
    final_return:'Devolver al líder',final_confirm:'Emitir número de empleado',reject:'Descartar',
    reassign_lead:'Cambiar líder',attachment_cleanup:'Adjunto eliminado'};
const provisional=p=>p.provisional_id?'<strong class="staff-todo">Cédula vencida · Aprobación temporal (revisión 30 días después de la contratación)</strong>':'';
const moves={hr_review:['hr_approve'],training_review:['training_confirm','return_to_hr'],
    in_training:['training_pass','retrain'],lead_review:['lead_approve','return_to_training'],
    final_review:['lead_approve','return_to_training']};
const tabs={archive:'Postulantes y origen',retention:'Rotación post-capacitación',queue:'Solicitudes',links:'Enlaces de postulación',summary:'Embudo de contratación',
    history:'Mis revisiones y comentarios',codes:'Códigos de líderes',blocks:'Lista de bloqueo',directory:'Personal y cuentas de trabajo'};
const esc=v=>escapeHtml(String(v??'—'));
const plain=v=>`<span translate="no">${esc(v)}</span>`;
function linkTitle({source,label}){
    const origin=source==='Recomendado'?'<span>Recomendado</span>':plain(source);
    return [source && origin,label && plain(label)].filter(Boolean).join(' · ')||'—';
}
const recruiter=p=>p.recruiter_id ? `${plain(p.recruiter_name)} (ID ${esc(p.recruiter_id)})`:'—';
function channel(p){
    const label=p.invite_label||p.referral_label;
    return `<small data-recruiter-name><span>Reclutador</span> · ${plain(p.recruiter_name)}</small>
        ${p.source||label?`<small data-channel>${linkTitle({source:p.source,label})}</small>`:''}`;
}
function recruiterFilter(rows){
    const owners=new Map(rows.filter(p=>p.recruiter_id).map(p=>[p.recruiter_id,p.recruiter_name]));
    return `<label><span>Reclutador</span><select data-recruiter><option value="">Todos los reclutadores</option>
        ${Array.from(owners,([id,name])=>`<option translate="no" value="${esc(id)}">${esc(name)} (ID ${esc(id)})</option>`).join('')}</select></label>`;
}
function filterResults(area){
    const select=area.querySelector('[data-recruiter]');
    if(select)select.onchange=()=>area.querySelectorAll('[data-owner]').forEach(row=>{
        row.hidden=!!select.value&&row.dataset.owner!==select.value;
    });
}
const stamp=v=>v?esc(formatDate(v)):'—';
const milestones=p=>[
    ['Inicio de capacitación (VE)',p.training_issued_at],
    ['Fecha de contratación (VE)',p.confirmed_at]
].filter(([,value])=>value).map(([title,value])=>`<small><span>${title}</span> · ${stamp(value)}</small>`).join('');
const request=(path,body)=>api('/api/staff/'+path,body?{method:'POST',body}:{});
const options=rows=>'<option value="">—</option>'+rows.map(r=>`<option value="${esc(r.id)}" translate="no">${esc(r.username)}</option>`).join('');
const flags=p=>p.qualification_flags.map(k=>`<span class="flag">${names[k]}</span>`).join('');
const eventList=events=>events.map(r=>`<p>${stamp(r.occurred_at)} · ${plain(r.actor_name)}
    · <span>${esc(actions[r.action]||r.action)}</span> ${plain(r.issued_number||'')} ${plain(r.note||'')}</p>`).join('');

function historyTable(rows){
    if(!rows.length)return '<p>Sin revisiones</p>';
    const titles=['Revisión (VE)','Nombre','Código de capacitación','Número de empleado','Líder','Reclutador',
        'Inicio de capacitación (VE)','Fecha de contratación (VE)','Resultado','Comentario o motivo','Revisor','Etapa actual'];
    return `<div class="roster-scroll"><table class="review-history">
        <thead><tr>${titles.map(t=>`<th>${t}</th>`).join('')}</tr></thead>
        <tbody>${rows.map(r=>`<tr>
            <td>${stamp(r.occurred_at)}</td><td>${plain(r.full_name)}</td><td>${plain(r.training_number)}</td>
            <td>${plain(r.number||(r.action!=='training_confirm'&&r.issued_number)||'—')}</td>
            <td>${plain(r.target_lead_name)}</td><td>${plain(r.recruiter_name)}</td>
            <td>${stamp(r.training_issued_at)}</td><td>${stamp(r.confirmed_at)}</td>
            <td>${esc(actions[r.action]||r.action)}</td><td class="feedback-note">${plain(r.note||'—')}</td>
            <td>${plain(r.actor_name)}</td><td>${esc(stages[r.current_stage]||r.current_stage)}</td>
        </tr>`).join('')}</tbody></table></div>`;
}

function feedback(hit){
    return hit?`<strong class="review-return staff-returned"><span>Devuelto</span> · ${plain(hit.note)}</strong>`:'';
}

const failure='No se pudo completar la operación. Actualiza y revisa los datos.';

export function warningBar(count){
    return count?`<strong class="staff-warning" role="status"><span>Alerta de lista negra</span> (${count}) · <span>Revise la coincidencia antes de aprobar o vincular cuentas.</span></strong>`:'';
}

export function warning(hit){
    if(!hit)return '';
    const fields=hit.fields.map(k=>k==='phone'?'<span>Teléfono</span>':'<span>Documento de identidad</span>');
    return `<strong class="staff-warning"><span>Alerta de lista negra</span> · ${fields.join(' / ')} · <span translate="no">${esc(hit.reason)}</span></strong>`;
}

async function review(root,p,refresh){
    const dialog=document.createElement('dialog');
    dialog.className='hire';
    root.append(dialog);
    if(p.preview_only){
        dialog.innerHTML=`<div class="hire-row"><h2>${plain(p.full_name)}</h2><button data-close>Cerrar</button></div>
            <section data-docs></section>`;
        dialog.querySelector('[data-close]').onclick=()=>dialog.close();
        dialog.onclose=()=>dialog.remove();
        dialog.showModal();
        preview(dialog,p);
        return;
    }
    const choices=p.can_review?moves[p.stage]:[];
    const answers=Object.entries(names).filter(([key])=>key in p).map(([k,label])=>{
        const v=p[k];
        const answer=typeof v==='number'&&k!=='age'?(v?'Sí':'No'):
            Array.isArray(v)?v.map(x=>`<span>${esc(x)}</span>`).join(' · '):plain(v);
        return `<dt>${label}</dt><dd>${answer}</dd>`;
    }).join('');
    dialog.innerHTML=`<div class="hire-row"><h2>${plain(p.full_name)}</h2>
        <select data-review-lang aria-label="Idioma / 语言" translate="no"><option value="es">Español</option><option value="zh">中文</option></select>
        <button data-close>Cerrar</button></div>
        ${provisional(p)}${warning(p.blacklist_alert)}<div class="steps">${Object.keys(moves).filter(k=>k!=='final_review'||p.stage===k).map(k=>`<span aria-current="${p.stage===k}">${stages[k]}</span>`).join('')}</div>
        <div class="split"><section><strong>${stages[p.stage]}</strong> · ${stamp(p.created_at)}
        ${channel(p)} · ${p.country==='bo'?'Bolivia':'Venezuela'}${activity(p)}<p>${plain(p.number||p.training_number)}</p>${milestones(p)}${flags(p)}
        ${p.history?.length?`<h3>Otras postulaciones</h3>${p.history.map(h=>`<p>${stamp(h.created_at)} · <b>${stages[h.stage]}</b> ${plain(h.reject_reason||'')}</p>`).join('')}`:''}
        <dl>${answers}</dl><p>${plain(p.notes||'')}</p>
        ${choices.length?`<form><div data-placement></div>
        <label><input type="checkbox" name="provisional_id">Cédula vencida · Aprobación temporal (revisión 30 días después de la contratación)</label>
        ${p.provisional_id?'<label><input type="checkbox" name="clear_provisional_id">Cédula vigente verificada · Quitar aprobación temporal</label>':''}
        <textarea name="reason" maxlength="500" placeholder="Comentario o motivo (opcional al aprobar, obligatorio al devolver o descartar)"></textarea>
        <div class="hire-actions">${[...choices,'reject'].map((k,i)=>`<button class="${i===0?'primary':k==='reject'?'danger':''}" value="${k}">${actions[k]}</button>`).join('')}</div></form>`:''}
        <p role="alert"></p><h3>Historial de revisión</h3>${eventList(p.events)}
        </section><section data-docs></section></div>`;
    const language=dialog.querySelector('[data-review-lang]');
    const picker=document.querySelector('.topbar .language-picker');
    language.value=picker.value;
    language.onchange=()=>{
        picker.value=language.value;
        picker.dispatchEvent(new Event('change'));
    };
    dialog.querySelector('[data-close]').onclick=()=>dialog.close();
    dialog.onclose=()=>dialog.remove();
    dialog.showModal();
    preview(dialog,p);
    const form=dialog.querySelector('form'), error=dialog.querySelector('[role=alert]');
    if(!form) return;
    for(const box of form.querySelectorAll('[name$="provisional_id"]'))box.onchange=()=>{
        if(box.checked)for(const other of form.querySelectorAll('[name$="provisional_id"]'))if(box!==other)other.checked=false;
    };
    form.onsubmit=async e=>{
        e.preventDefault();
        if(form.inert||!e.submitter) return;
        const action=e.submitter.value, reason=form.elements.reason.value.trim();
        const body={action,revision:p.revision,reason};
        if(['hr_approve','training_confirm','training_pass','lead_approve','final_confirm'].includes(action)){
            for(const key of ['provisional_id','clear_provisional_id'])if(form.elements[key]?.checked)body[key]=true;
        }
        if(['return_to_hr','return_to_training','reject','final_return'].includes(action)&&!reason){
            error.textContent='Escribe el motivo.';return;
        }
        if(action==='lead_approve'){
            body.lead_id=Number(form.elements.lead?.value);
            if(!body.lead_id){error.textContent='Selecciona un líder.';return;}
        }
        form.inert=true;
        try {
            const result=await request('candidates/'+p.id+'/review',body);
            dialog.close();
            refresh(result.issued_number);
        } catch(err) {error.textContent=err.message;}
        finally {form.inert=false;}
    };
    if(choices.includes('lead_approve')){
        try {
            const {leads}=await request('targets?team_id='+p.team_id);
            form.querySelector('[data-placement]').innerHTML=`<label>Líder<select name="lead">${options(leads)}</select></label>`;
            form.elements.lead.value=p.lead_id||'';
        } catch(err) {error.textContent=err.message;}
    }
}

function changePassword(root,button){
    const dialog=document.createElement('dialog');
    dialog.className='hire';
    dialog.innerHTML=`<form>
        <h2>Cambiar contraseña</h2>
        <label>Contraseña actual<input name="current_password" type="password" required maxlength="256" autocomplete="current-password"></label>
        <label>Nueva contraseña (6–256 caracteres)<input name="new_password" type="password" required minlength="6" maxlength="256" autocomplete="new-password"></label>
        <label>Confirmar contraseña<input name="confirm" type="password" required minlength="6" maxlength="256" autocomplete="new-password"></label>
        <p role="alert"></p><button type="button">Cancelar</button><button class="primary">Guardar</button></form>`;
    root.append(dialog);
    const form=dialog.querySelector('form'), alert=form.querySelector('[role=alert]');
    dialog.onclose=()=>{form.reset();dialog.remove();};
    form.querySelector('[type=button]').onclick=()=>dialog.close();
    form.onsubmit=async event=>{
        event.preventDefault();
        const {current_password,new_password,confirm}=Object.fromEntries(new FormData(form));
        if(new_password!==confirm){alert.textContent='Las contraseñas no coinciden';return;}
        const save=form.querySelector('.primary');
        save.disabled=true;
        try{
            await api('/api/auth/password',{method:'POST',body:{current_password,new_password}});
            dialog.close();
            button.nextElementSibling.textContent='Contraseña actualizada';
        }catch{alert.textContent=failure;}
        finally{save.disabled=false;}
    };
    dialog.showModal();
}

export const canEditCodes=user=>user.role==='admin'||(user.role==='team_admin'&&user.staff_onboarding===true&&user.staff_roster===true);

export async function codeEditor(area,fixedTeam){
    const viewer=state.user;
    if(!canEditCodes(viewer))return;
    const locked=viewer.role==='team_admin'?viewer.id:fixedTeam;
    const valid=()=>area.isConnected&&state.user===viewer;
    area.innerHTML='<p role="alert"></p>';
    const error=area.firstChild;
    try{
        const teams=locked==null?(await request('targets')).teams:[];
        if(!valid())return;
        area.insertAdjacentHTML('beforeend',`<form class="hire-actions">
            ${locked==null?`<label>Equipo<select name="team" required>${options(teams)}</select></label>`:''}
            <label>Líder<select name="lead_id" required></select></label>${countryField}
            <label>Código<input name="code" pattern="[A-Za-z0-9]{1,2}" required></label>
            <label>Próximo número<input type="number" name="next_seq" min="1" value="1" required></label>
            <button>Guardar</button></form><p role="status"></p><div data-codes></div>`);
        const form=area.querySelector('form'),list=area.querySelector('[data-codes]'),notice=area.querySelector('[role=status]');
        const {team,lead_id,country,code,next_seq}=form.elements;
        let codes=[],revision=0;
        function select(){
            const prior=codes.find(c=>c.lead_id===Number(lead_id.value)&&c.country===country.value);
            next_seq.value=prior?.next_seq||1;
            code.value=prior?.code||'';
        }
        lead_id.onchange=country.onchange=select;
        async function load(selected=''){
            const id=locked??team.value,seq=++revision;
            error.textContent=notice.textContent='';
            lead_id.replaceChildren();
            list.replaceChildren();
            select();
            if(!id)return;
            try{
                const [result,{leads}]=await Promise.all([request('lead-codes'),request('targets?team_id='+id)]);
                if(!valid()||seq!==revision)return;
                codes=result.codes;
                lead_id.innerHTML=options(leads);
                lead_id.value=selected;
                select();
                list.innerHTML=leads.map(l=>codes.filter(c=>c.lead_id===l.id).map(c=>
                    `<p>${plain(l.username)} · ${c.country.toUpperCase()} · ${plain(c.code)} · ${c.next_seq}</p>`).join('')).join('');
            }catch(err){if(valid()&&seq===revision)error.textContent=err.message;}
        }
        form.onsubmit=async e=>{
            e.preventDefault();
            if(form.inert||!valid())return;
            form.inert=true;
            error.textContent=notice.textContent='';
            try{
                const selected=lead_id.value;
                await request('lead-codes',{code:code.value,country:country.value,lead_id:Number(selected),next_seq:Number(next_seq.value)});
                if(!valid())return;
                await load(selected);
                notice.textContent='Guardado';
            }catch(err){error.textContent=err.message;}
            finally{form.inert=false;}
        };
        if(team){
            team.onchange=()=>load();
            if(teams.length)team.value=teams[0].id;
        }
        await load();
    }catch(err){error.textContent=err.message;}
}

export function mount(root){
    const viewer=state.user, admin=viewer.role==='admin', hr=viewer.role==='hr_recruiter', trainer=viewer.role==='trainer';
    const menu=admin?['queue','history','links','summary','archive','retention','codes','blocks','directory']:
        hr?['queue','links','summary','archive']:trainer?['queue','history','retention',...(viewer.group_lead && viewer.permissions.includes('agent-report')?['directory']:[])]:
        viewer.role==='team_admin'?(viewer.staff_roster?['queue','history','links','summary','archive','retention',...(canEditCodes(viewer)?['codes']:[]),'directory']:['links']):['queue','directory'];
    root.innerHTML=`<div class="hire"><h1>Ingreso de personal</h1>
        ${hr?'<button data-password>Cambiar contraseña</button><span aria-live="polite"></span>':''}<div class="hire-actions">
        ${menu.map(k=>`<button data-tab="${k}">${k==='history'&&!trainer?'Historial de revisiones':trainer&&k==='directory'?'Personal y cuentas':k==='summary'&&viewer.role==='team_admin'?'Resumen':tabs[k]}</button>`).join('')}</div>
        <p role="alert"></p><section data-area></section></div>`;
    const error=root.querySelector('[role=alert]');
    window.trainingPoolEntry(root.querySelector('[data-tab]'));
    if(hr) root.querySelector('[data-password]').onclick=e=>changePassword(root,e.currentTarget);
    let owner='';
    let selected=hr?'hr_review':trainer?'training_review':admin?'':'lead_review';
    const valid=()=>root.isConnected&&viewer===state.user;
    async function open(tab,notice){
        if(!valid()) return;
        if(tab==='directory') return window.StaffUI.open();
        error.textContent='';
        root.querySelectorAll('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.tab===tab));
        const area=document.createElement('section');
        area.dataset.area='';
        root.querySelector('[data-area]').replaceWith(area);
        const get=q=>area.querySelector(q);
        const refresh=number=>open(tab,number||'OK');
        function handle(selector,fn){
            area.querySelectorAll(selector).forEach(el=>{
                const submit=el.tagName==='FORM';
                el[submit?'onsubmit':'onclick']=async e=>{
                    e.preventDefault();
                    if(el.inert||!valid()) return;
                    el.inert=true;
                    error.textContent='';
                    try {await fn(submit?Object.fromEntries(new FormData(el)):el.dataset,el);}
                    catch {if(area.isConnected) error.textContent=failure;}
                    finally {el.inert=false;}
                };
            });
        }
        try {
            if(tab==='queue'){
                const {candidates}=await request('candidates');
                const available=Object.keys(stages).filter(k=>admin||hr||(trainer?['training_review','in_training'].includes(k):['hr_review','lead_review','final_review'].includes(k)));
                area.innerHTML=`${warningBar(candidates.filter(p=>p.blacklist_alert).length)}<div class="hire-row"><select data-stage><option value="">Todas las etapas</option>
                    ${available.map(k=>`<option value="${k}">${stages[k]}</option>`).join('')}</select>
                    ${hr?'':recruiterFilter(candidates)}
                    <button data-refresh>Actualizar</button></div><div class="hire-list"></div>`;
                const stage=get('[data-stage]');
                const rh=get('[data-recruiter]');
                if(rh){
                    rh.value=owner;
                    if(rh.selectedIndex<0)rh.value='';
                    rh.onchange=()=>stage.onchange();
                }
                stage.value=selected;
                get('[data-refresh]').onclick=()=>open(tab);
                stage.onchange=()=>{
                    selected=stage.value;
                    owner=rh?.value||'';
                    const rows=candidates.filter(p=>(!selected||p.stage===selected)&&(!owner||String(p.recruiter_id)===owner));
                    get('.hire-list').innerHTML=rows.map(p=>`<button class="person" data-person="${esc(p.id)}">
                        <strong>${plain(p.full_name)}</strong>${provisional(p)}${warning(p.blacklist_alert)}${feedback(p.latest_feedback)}${channel(p)}<span>${stages[p.stage]}</span>
                        ${plain(p.training_number||'')}${milestones(p)}<small>${stamp(p.created_at)}</small>${flags(p)}</button>`).join('')||'Sin solicitudes';
                    handle('[data-person]',async d=>{
                        const p=await request('candidates/'+d.person);
                        if(valid()&&area.isConnected) await review(root,p,refresh);
                    });
                };
                stage.onchange();
            }
            if(tab==='archive'||tab==='retention')await insights({area,tab,viewer,request,handle,stages,plain,esc,stamp,
                inspect:async id=>{
                    const person=await request('candidates/'+id);
                    if(valid()&&area.isConnected)await review(root,person,refresh);
                }});
            if(tab==='history'){
                const teams=admin?(await request('targets')).teams:[];
                area.innerHTML=`<form class="hire-actions" data-history>
                    ${admin?`<label>Equipo<select name="team_id">${options(teams)}</select></label>`:''}
                    <label>Resultado<select name="action">
                        <option value="all">Todos</option><option value="approved">Aprobados</option>
                        <option value="returned">Devueltos</option><option value="rejected">Descartados</option>
                    </select></label>
                    <label>Desde<input type="date" name="date_from"></label>
                    <label>Hasta<input type="date" name="date_to"></label>
                    <label>Buscar<input type="search" name="q" maxlength="500"></label>
                    <button class="primary">Consultar</button></form><div data-results></div>`;
                handle('form',async filters=>{
                    get('[data-results]').replaceChildren();
                    const query=new URLSearchParams(Object.entries(filters).filter(([,v])=>v));
                    const {history}=await request('candidates?history=1&'+query);
                    if(valid()&&area.isConnected)get('[data-results]').innerHTML=historyTable(history);
                });
                get('form').requestSubmit();
            }
            if(tab==='summary'){
                area.innerHTML='<form class="hire-actions"><label>Desde<input type="date" name="date_from"></label><label>Hasta<input type="date" name="date_to"></label><button>Consultar</button></form><div data-results></div>';
                handle('form',async d=>{
                    const query=new URLSearchParams(Object.entries(d).filter(([,v])=>v));
                    const {recruiters}=await request('recruiter-summary?'+query);
                    get('[data-results]').innerHTML=(hr?'':recruiterFilter(recruiters))+(recruiters.map(r=>
                        `<section data-owner="${esc(r.recruiter_id)}"><strong>${recruiter(r)}</strong>
                        <p><span>Postulaciones</span> ${r.total} · <span>Capacitados</span> ${r.trained} (${(100*r.training_rate).toFixed(1)}%)
                        · <span>Contratados</span> ${r.confirmed} (${(100*r.conversion_rate).toFixed(1)}%) · <span>Descartados</span> ${r.rejected}</p>
                        ${Object.entries(r.counts).map(([k,v])=>`<span>${stages[k]}</span> ${v}`).join(' · ')}</section>`).join('')||'Sin solicitudes');
                    filterResults(area);
                });
                get('form').requestSubmit();
            }
            if(tab==='links'){
                const {links,recruiters}=await request('links');
                area.innerHTML=`<form class="hire-actions">${admin?'<label>ID de reclutador<input type="number" min="1" name="recruiter_id" required></label>':hr?'':`
                    <label>Reclutador<select required name="recruiter_id"><option value="">Seleccionar</option>
                    ${recruiters.map(u=>`<option translate="no" value="${u.id}">${esc(u.full_name||u.username)} · ${esc(u.username)}</option>`).join('')}</select></label>`}
                    <label>Origen<select name="source" required>
                        <option value="">—</option>
                        <option value="Computrabajo" translate="no">Computrabajo</option>
                        <option value="Facebook" translate="no">Facebook</option>
                        <option value="Recomendado">Recomendado</option>
                    </select></label>
                    <label>Etiqueta<input name="label" maxlength="100" pattern=".*\\S.*" disabled></label>
                    ${countryField}<label>Usos máximos<input name="max_uses" type="number" min="0" value="1" required></label>
                    <label>Horas de validez<input name="hours" type="number" min="1" max="48" value="24" required></label>
                    <button class="primary">Crear enlace</button></form><p data-link></p>
                    ${hr?'':recruiterFilter(links)}
                    ${links.map(l=>`<p data-owner="${esc(l.recruiter_id)}">${linkTitle(l)} · ${l.country.toUpperCase()} · ${recruiter(l)} · ${l.used_count}/${l.max_uses||'∞'} · ${stamp(l.expires_at)}
                    ${l.revoked_at?'<span>Revocado</span>':`<button data-revoke="${l.id}">Revocar</button>`}</p>`).join('')}`;
                filterResults(area);
                const {source,label}=get('form').elements;
                source.onchange=()=>{
                    const referred=source.value==='Recomendado';
                    label.disabled=!referred;
                    label.required=referred;
                    label.placeholder=referred?'Nombre del líder':'';
                    if(!referred) label.value='';
                };
                source.onchange();
                handle('form',async d=>{
                    d.ttl_minutes=Number(d.hours)*60;
                    delete d.hours;
                    if(d.source==='Recomendado') d.label=d.label.trim();
                    for(const k of ['max_uses','recruiter_id']) if(k in d) d[k]=Number(d[k]);
                    const link=await request('links',d);
                    get('[data-link]').innerHTML='<label>Copia el enlace ahora. Solo se muestra una vez.<input readonly></label><button data-revoke>Revocar</button>';
                    const input=get('[readonly]');
                    input.value=location.origin+'/apply/'+link.token;
                    input.select();
                    get('[data-link] button').dataset.revoke=link.id;
                    bindRevoke();
                });
                function bindRevoke(){handle('[data-revoke]',async d=>{await request('links',{revoke:d.revoke});refresh();});}
                bindRevoke();
            }
            if(tab==='codes')await codeEditor(area);
            if(tab==='blocks'){
                const {entries}=await request('blacklist');
                area.innerHTML=`<form class="hire-actions"><label>Telefono<input name="phone"></label>
                    <label>Cedula de Identidad<input name="identity"></label><label>Motivo<input name="reason" required></label>
                    <button>Bloquear</button></form>
                    ${entries.map(r=>`<section>${plain(r.full_name)} · ${plain(r.reason)} · ${stamp(r.created_at)}
                    ${r.lifted_at?'<span>Desbloqueado</span>':`<form class="hire-actions" data-lift="${r.id}"><label>Motivo<input name="lift_reason" required></label><button>Desbloquear</button></form>`}</section>`).join('')}`;
                handle('form',async (d,form)=>{
                    if(!d.phone) delete d.phone;
                    if(!d.identity) delete d.identity;
                    if(d.lift_reason) d.lift=form.dataset.lift;
                    await request('blacklist',d);refresh();
                });
            }
            if(notice) area.insertAdjacentHTML('afterbegin',`<p role="status"><span>Guardado</span> ${plain(notice)}</p>`);
        } catch {if(area.isConnected) error.textContent=failure;}
    }
    root.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>open(b.dataset.tab));
    open(menu[0]);
}
