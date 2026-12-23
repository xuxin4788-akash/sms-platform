import {api} from '../core/api.js';
import {state,language} from '../core/state.js';
import {escapeHtml,formatDate} from '../core/format.js';
import {names,questions,regions,power} from './application.js';
import {activity} from './activity.js';

const esc=v=>escapeHtml(String(v??''));
const plain=v=>`<span translate="no">${esc(v||'—')}</span>`;
const t=s=>language()==='zh'?(window.panelLabels[s]||s):s;
const staff='/api/staff/', portal='/api/staff-portal/';
const post=(path,body={})=>api(path,{method:'POST',body});
const countries={ve:'Venezuela',bo:'Bolivia'};
const payoutHint='Solo números, sin espacios. Los empleados de Bolivia pueden dejarlo vacío.';
const verify='No compartas tu cuenta. Verifica cada dígito de tu propio Binance ID. Asumes el riesgo de pagos incorrectos.';
const payoutInfo='La primera confirmación es inmediata. Todo cambio posterior requiere aprobación del administrador de equipo.';
const payField=p=>`<label>Binance ID<input name="payout_account" value="${esc(p.payout_account)}" inputmode="numeric" pattern="[0-9]+" maxlength="32" autocomplete="off"></label>
    <small>${payoutHint}</small>`;
const select=(key,title,map,selected='all')=>`<label><span>${title}</span><select name="${key}">
    ${Object.entries(map).map(([k,v])=>`<option value="${esc(k)}" ${String(selected)===k?'selected':''}>${esc(v)}</option>`).join('')}</select></label>`;
const people=rows=>Object.fromEntries(rows.map(r=>[r.id,r.username]));
const save='<p role="alert"></p><button class="primary" type="submit">Guardar</button>';

function bind(form,send){
    form.onsubmit=async e=>{
        e.preventDefault();
        if(form.inert)return;
        form.inert=true;
        try{await send(Object.fromEntries(new FormData(form)));}
        catch(err){form.querySelector('[role=alert]').textContent=err.message;}
        finally{form.inert=false;}
    };
}
function popup(root,html){
    const d=document.createElement('dialog');
    d.className='hire';
    d.innerHTML=`<button data-back>Cerrar</button>${html}<p role="alert"></p>`;
    root.append(d);
    d.querySelector('[data-back]').onclick=()=>d.close();
    d.onclose=()=>d.remove();
    d.showModal();
    return d;
}
function password(root,first){
    const html=`<section><h2>Cambiar contraseña</h2>
        ${first?'<strong>Debes cambiar la contraseña inicial 123456 antes de continuar.</strong>':''}
        <p>Usa de 8 a 128 caracteres y combina al menos dos tipos entre letras, números y símbolos. No compartas ni reutilices la contraseña.</p>
        <p>Las sesiones de otros dispositivos se cerrarán.</p>
        <form><label>Contraseña actual<input required type="password" name="current_password" autocomplete="current-password"></label>
        <label>Nueva contraseña<input required type="password" name="new_password" minlength="8" maxlength="128" autocomplete="new-password"></label>
        <label>Confirmar contraseña<input type="password" name="confirm" required autocomplete="new-password"></label>${save}</form></section>`;
    const host=first?root:popup(root,html);
    if(first)host.innerHTML=html;
    bind(host.querySelector('form'),async d=>{
        if(d.confirm!==d.new_password)throw Error(t('Las contraseñas no coinciden'));
        delete d.confirm;
        await post(portal+'password',d);
        location.reload();
    });
}

function editor(p,leads){
    const options=Object.fromEntries(regions(p.country).map(k=>[k,k]));
    return `<form data-edit autocomplete="off">
        <div class="hire-grid">
        ${leads?`<label>Nombre completo<input name="full_name" value="${esc(p.full_name)}" required maxlength="100"></label>
        ${select('lead_id','Líder',{'':'Sin asignar',...people(leads)},p.lead_id||'')}`:''}
        <label>Telefono<input type="tel" name="contact_phone" value="${esc(p.contact_phone)}"></label>
        <label>Email<input type="email" name="email" value="${esc(p.email)}"></label>
        ${select('residence_state',names.residence_state,{'':'—',...options},p.residence_state)}
        <div>${payField(p)}</div></div>
        <p class="flag">${verify}</p>${leads?'':`<p>${payoutInfo}</p>`}
        <div class="hire-grid">${Object.entries(questions).map(([k,v])=>select(k,v,{'':'—',1:'Sí',0:'No'},p[k]??'')).join('')}</div>
        <fieldset><legend>${names.power_backup}</legend>${power.map(k=>`<label><input type="checkbox" name="power_backup" value="${k}" ${p.power_backup.includes(k)?'checked':''}>${k}</label>`).join('')}</fieldset>
        <label>Otro<input name="power_backup_other" maxlength="120" value="${esc(p.power_backup_other)}"></label>
        ${save}</form>`;
}
function onEdit(host,p,send){
    const form=host.querySelector('[data-edit]');
    bind(form,async data=>{
        data.power_backup=new FormData(form).getAll('power_backup');
        if('lead_id' in data)data.lead_id=Number(data.lead_id)||null;
        for(const k of Object.keys(questions))data[k]=data[k]===''?null:Number(data[k]);
        const changes=Object.fromEntries(Object.entries(data).filter(([k,v])=>JSON.stringify(p[k]??'')!==JSON.stringify(v??'')));
        if(!Object.keys(changes).length)throw Error(t('Sin cambios'));
        if('payout_account' in changes&&!confirm(t(verify)))return;
        await send(changes);
    });
}
const fields={...names,payout_account:'Binance ID'};
function changes(r){
    const show=v=>plain(Array.isArray(v)?v.join(', '):String(v??''));
    return Object.entries(r.changes).map(([k,v])=>`<p><strong>${esc(fields[k])}</strong> · ${show(r.previous[k])} → ${show(v)}</p>`).join('');
}

async function personal(root){
    if(state.user.must_change_password)return password(root,true);
    const p=await api(portal+'me');
    const statuses={pending:'Pendiente',approved:'Aprobada',rejected:'Rechazada',canceled:'Cancelada'};
    root.innerHTML=`<div class="hire-row"><h1>Mi ficha personal</h1><button data-password>Cambiar contraseña</button></div>
        ${p.last_day?`<strong class="flag"><span>Baja registrada. Último día de acceso en Venezuela</span> · ${p.last_day} · <span>El acceso termina al día siguiente.</span></strong>`:''}
        <section><div class="hire-row"><h2>${plain(p.number)} · ${plain(p.full_name)}</h2>${countries[p.country]}
        <button data-photo>Foto del empleado</button></div><p>${plain(p.contact_phone)} · ${plain(p.email)} · ${plain(p.residence_state)}</p>
        <p>Binance ID · ${plain(p.payout_account)}</p>
        ${p.payout_account?'':`<form data-pay>${payField(p)}<p class="flag">${verify}</p><p>${payoutInfo}</p>
        <label><input type="checkbox" required> Confirmo que es mi cuenta</label>${save}</form>`}</section>
        <section><h2>Solicitar cambios</h2>${editor(p)}</section>
        <section><h2>Mis solicitudes</h2>${p.requests.map(r=>`<article><b>${statuses[r.status]}</b> · ${formatDate(r.created_at)}
        ${changes(r)}${plain(r.review_note)} ${r.status==='pending'?`<button data-cancel="${esc(r.id)}">Retirar solicitud</button>`:''}</article>`).join('')}</section><p role="alert"></p>`;
    root.querySelector('[data-password]').onclick=()=>password(root,false);
    root.querySelector('[data-photo]').onclick=()=>{
        const d=popup(root,`<img alt="Foto del empleado" style="display:block;max-height:70vh;max-width:100%" src="${staff}${p.id}/attachments/portrait">`);
        d.querySelector('img').onerror=()=>d.querySelector('[role=alert]').textContent=t('No disponible');
    };
    const pay=root.querySelector('[data-pay]');
    if(pay)bind(pay,async data=>{await post(portal+'payout',{...data,confirmed:true});await personal(root);});
    onEdit(root,p,async changes=>{await post(portal+'change-requests',{changes});await personal(root);});
    const cancel=root.querySelector('[data-cancel]');
    if(cancel)cancel.onclick=async()=>{
        try{await post(portal+'change-requests/'+cancel.dataset.cancel+'/cancel');await personal(root);}
        catch(err){root.lastElementChild.textContent=err.message;}
    };
}

async function detail(root,id,leads,refresh){
    const path=staff+'roster/'+id;
    const p=await api(path);
    if(!root.isConnected)return;
    const active=p.binding_history.filter(b=>!b.ended_at);
    const d=popup(root,`<section><h2>${plain(p.number)} · ${plain(p.full_name)} · ${countries[p.country]}</h2>
        ${activity(p)}
        ${p.requests.map(r=>`<article><h2>Solicitud pendiente</h2>
        ${'payout_account' in r.changes?'<strong class="flag">Verifica el Binance ID con el titular antes de aprobar.</strong>':''}
        ${changes(r)}${plain(r.note)}
        <label>Motivo<input name="note"></label><button data-op="approve">Aprobar</button><button data-op="reject">Rechazar</button></article>`).join('')}
        ${editor(p,leads)}</section><section><h2>Acceso personal</h2>
        ${p.expired?'Acceso vencido':p.portal_user_id?'<button data-op="reset-password">Restablecer contraseña</button>':p.enabled?'<button data-op="portal">Crear cuenta personal</button>':''}
        ${p.resigned_at?plain(p.resign_reason):'<label>Motivo<input name="reason" maxlength="500"></label><button class="danger" data-op="resign">Registrar baja</button>'}
        </section>`);
    const done=()=>{d.close();refresh();};
    onEdit(d,p,async changes=>{await api(path,{method:'PUT',body:{revision:p.revision,...changes}});done();});
    d.querySelectorAll('[data-op]').forEach(b=>b.onclick=async()=>{
        const op=b.dataset.op;
        let data={},url=path+'/'+op;
        try{
            if(op==='reset-password'&&!confirm(t('¿Restablecer a 123456, cerrar la sesión y exigir una nueva contraseña al ingresar?')))return;
            if(op==='resign'){
                data={reason:d.querySelector('[name=reason]').value.trim(),revision:p.revision,account_ids:active.map(x=>x.account_id).sort((a,b)=>a-b)};
                if(!data.reason)throw Error(t('Escribe el motivo.'));
                if(!confirm(t('Se desvinculan de inmediato las cuentas indicadas. Acceso personal hasta el día 10 del mes siguiente. El historial se conserva permanentemente y no se puede eliminar. ¿Continuar?')+'\n'+(active.map(x=>x.username).join(', ')||'—')))return;
            }
            if(['approve','reject'].includes(op)){
                data={action:op,note:d.querySelector('[name=note]').value.trim()};
                if(op==='reject'&&!data.note)throw Error(t('Escribe el motivo.'));
                url=staff+'change-requests/'+p.requests[0].id+'/review';
            }
            b.disabled=true;
            await post(url,data);done();
        }catch(err){d.lastElementChild.textContent=err.message;b.disabled=false;}
    });
}

export async function mount(container,page){
    container.innerHTML='<div class="hire"></div>';
    const root=container.firstElementChild;
    if(page==='my-profile')return personal(root);
    const lead=page==='lead-staff';
    root.innerHTML=`${lead?'<h1 data-lead-title>Mi equipo</h1>':'<h1>Nómina de empleados</h1>'}
        <section><form class="hire-actions">
        ${!lead&&state.user.role==='admin'?'<label>Equipo<select name="team_id"></select></label>':''}
        ${select('status','Estado',{all:'Todos',active:'Activo',resigned:'Baja'})}
        ${lead?'':select('country','País',{all:'Todos',...countries})+
            '<label>Líder<select name="lead_id"></select></label>'+
            select('payout','Binance ID',{all:'Todos',filled:'Registrado',empty:'Sin registrar'})+
            select('portal','Acceso personal',{all:'Todos',created:'Creado',missing:'Sin crear',must_change:'Cambio obligatorio',expired:'Acceso vencido'})+
            select('pending','Solicitudes',{all:'Todos',yes:'Pendiente'})}
        <label>Buscar<input type="search" name="q"></label><button class="primary">Consultar</button></form></section>
        <p role="alert"></p><div data-results></div>`;
    const form=root.querySelector('form'), area=root.querySelector('[data-results]'),error=root.querySelector('[role=alert]');
    let generation=0;
    async function load(n=1){
        const seq=++generation;
        const params=new URLSearchParams(new FormData(form));
        params.set('page',n);
        area.replaceChildren();
        error.textContent='';
        try{
            const data=await api(staff+(lead?'lead-roster':'roster')+'?'+params);
            if(seq!==generation||!root.isConnected)return;
            const {profiles,summary,leads}=data;
            if(!lead){
                const {team_id,lead_id}=form.elements;
                if(team_id)team_id.replaceChildren(...data.teams.map(r=>new Option(r.username,r.id,false,r.id===data.team_id)));
                lead_id.replaceChildren(new Option(t('Todos'),'all'),new Option(t('Sin asignar'),'unassigned'),...leads.map(r=>new Option(r.username,r.id)));
                lead_id.value=params.get('lead_id')||'all';
            }
            area.innerHTML=`${lead?'':`<p role="status"><span>Total</span> ${summary.total} · <span>Activos</span> ${summary.active} · <span>Baja</span> ${summary.total-summary.active} · <span>Pendiente</span> ${summary.pending} · Binance ID ${summary.filled} · <span>Acceso personal</span> ${summary.created}</p>`}
                <div class="hire-list">${profiles.map(p=>`<button class="person" data-person="${esc(p.id)}"><b>${plain(p.number)} · ${plain(p.full_name)}</b>
                ${countries[p.country]} · ${plain(p.contact_phone)} <span>${p.enabled?'Activo':'Baja'}</span>
                ${lead?'<span>Copiar teléfono</span>':`<span>${p.pending?'Pendiente':p.expired?'Acceso vencido':p.must_change_password?'Cambio obligatorio':p.portal_user_id?'Creado':'Sin crear'}</span>`}</button>`).join('')||'Sin resultados'}</div>
                ${n>1?'<button data-prev>Anterior</button>':''} ${!lead&&summary.total>n*data.page_size?'<button data-next>Siguiente</button>':''}`;
            area.querySelectorAll('[data-person]').forEach((b,i)=>b.onclick=async()=>{
                try{
                    if(lead){await navigator.clipboard.writeText(profiles[i].contact_phone||'');b.lastElementChild.textContent=t('Copiado');}
                    else await detail(root,b.dataset.person,leads,()=>load(n));
                }catch(err){error.textContent=err.message;}
            });
            for(const [key,delta] of [['prev',-1],['next',1]]){
                const b=area.querySelector('[data-'+key+']');
                if(b)b.onclick=()=>load(n+delta);
            }
        }catch(err){if(seq===generation)error.textContent=err.message;}
    }
    form.onsubmit=e=>{e.preventDefault();load();};
    form.onchange=e=>{
        if(e.target.name==='team_id')form.elements.lead_id.value='all';
        if(e.target.tagName==='SELECT')load();
    };
    await load();
}
