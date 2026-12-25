import {mountCapture} from './capture.js';
import {canEditCodes,codeEditor,warning,warningBar} from './workbench.js';
import {downloadSheet,importDialog} from '../core/spreadsheet.js';
import {api} from '../core/api.js';
import {state,language} from '../core/state.js';
import {escapeHtml,formatDate} from '../core/format.js';
import {names,questions,regions,power,cleanIdentity} from './application.js';
import {preview} from './preview.js';
import {activity} from './activity.js';

const esc=v=>escapeHtml(String(v??''));
const plain=v=>`<span translate="no">${esc(v||'—')}</span>`;
const t=s=>language()==='zh'?(window.panelLabels[s]||s):s;
const staff='/api/staff/', portal='/api/staff-portal/';
const post=(path,body={})=>api(path,{method:'POST',body});
const countries={ve:'Venezuela',bo:'Bolivia'};
const payoutHint='Solo números, sin espacios. Los empleados de Bolivia pueden dejarlo vacío.';
const verify='No compartas tu cuenta. Verifica cada dígito de tu propio Binance ID. Asumes el riesgo de pagos incorrectos.';
const payoutInfo='El registro y los cambios requieren una foto en vivo y aprobación del administrador.';
const payField=(p,double=false)=>`<label>Binance ID<input name="payout_account" value="${esc(p.payout_account)}" inputmode="numeric" pattern="[0-9]+" maxlength="32" autocomplete="off"></label>
    ${double?`<label>Confirmar Binance ID<input name="repeat_payout" inputmode="numeric" pattern="[0-9]+" maxlength="32" autocomplete="off"></label>`:''}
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
    if(first)host.innerHTML=`<section class="welcome">
        <h2>¡Bienvenido al sistema Pagoserve SMS!</h2>
        <b>${plain(state.user.username)} · ${plain(state.user.full_name)}</b>
        <p>Cambia tu clave inicial (123456). Después revisa tu equipo, líder, teléfono, correo, documento y cuenta de pago. Completa los datos que faltan y solicita una corrección o contacta al administrador si hay errores.</p>
        </section>${html}`;
    bind(host.querySelector('form'),async d=>{
        if(d.confirm!==d.new_password)throw Error(t('Las contraseñas no coinciden'));
        delete d.confirm;
        await post(portal+'password',d);
        location.reload();
    });
}

const milestones={training_issued_at:'Inicio de capacitación (VE)',confirmed_at:'Fecha de contratación (VE)'};
function milestoneFields(p){
    return Object.entries(milestones).map(([key,title])=>state.user.role==='admin'
        ?`<label><span>${title}</span><input type="datetime-local" step="1" name="${key}" value="${esc((p[key]||'').replace(' ','T'))}"></label>`
        :`<div><span>${title}</span><br>${plain(p[key])}</div>`).join('');
}

function editor(p,leads){
    const options=Object.fromEntries(regions(p.country).map(k=>[k,k]));
    return `<form data-edit autocomplete="off">
        <div class="hire-grid">
        ${leads?milestoneFields(p):''}
        ${leads?`<label>Nombre completo<input name="full_name" value="${esc(p.full_name)}" required maxlength="100"></label>
        ${select('lead_id','Líder',{'':'Sin asignar',...people(leads)},p.lead_id||'')}`:''}
        <label>Telefono<input type="tel" name="contact_phone" value="${esc(p.contact_phone)}"></label>
        <label>Email<input type="email" name="email" value="${esc(p.email)}"></label>
        ${select('residence_state',names.residence_state,{'':'—',...options},p.residence_state)}
        ${leads?`<label>Notas<textarea name="notes" maxlength="500">${esc(p.notes)}</textarea></label>`:''}
        ${p.country==='ve'&&leads?`<p>Binance ID · ${plain(p.payout_account)}</p>`:leads||p.country==='ve'?payField(p,!leads):''}</div>
        ${leads||p.country==='ve'?`<p class="flag">${verify}</p>${leads?'':`<p>${payoutInfo}</p>
        <div data-capture>
            <button type="button" data-direct>Usar cámara</button>
            <button type="button" data-scan>Escanear con el móvil</button>
            <div data-viewfinder aria-live="polite"></div>
        </div>`}`:''}
        <div class="hire-grid">${Object.entries(questions).map(([k,v])=>select(k,v,{'':'—',1:'Sí',0:'No'},p[k]??'')).join('')}</div>
        <fieldset><legend>${names.power_backup}</legend>${power.map(k=>`<label><input type="checkbox" name="power_backup" value="${k}" ${p.power_backup.includes(k)?'checked':''}>${k}</label>`).join('')}</fieldset>
        <label>Otro<input name="power_backup_other" maxlength="120" value="${esc(p.power_backup_other)}"></label>
        ${save}</form>`;
}
function onEdit(host,p,send,photo=null){
    const form=host.querySelector('[data-edit]');
    bind(form,async data=>{
        if('repeat_payout' in data && 'payout_account' in data && data.payout_account!==p.payout_account && data.payout_account!==data.repeat_payout)
            throw Error(t('Los ID de Binance no coinciden.'));
        delete data.repeat_payout;
        data.power_backup=new FormData(form).getAll('power_backup');
        if('lead_id' in data)data.lead_id=Number(data.lead_id)||null;
        for(const key of Object.keys(milestones)){
            if(!(key in data))continue;
            const value=data[key].replace('T',' ');
            data[key]=value.length===16?value+':00':value;
        }
        for(const k of Object.keys(questions))data[k]=data[k]===''?null:Number(data[k]);
        const changes=Object.fromEntries(Object.entries(data).filter(([k,v])=>JSON.stringify(p[k]??'')!==JSON.stringify(v??'')));
        if(!Object.keys(changes).length)throw Error(t('Sin cambios'));
        let captureId;
        if('payout_account' in changes){
            if(photo){
                captureId=photo();
                if(!changes.payout_account||!captureId)throw Error(t('Verifica el ID y toma una foto.'));
            }
            if(!confirm(t(verify)))return;
        }
        await send(changes,captureId);
    });
}
const fields={...names,payout_account:'Binance ID'};
function changes(r){
    const show=(k,v)=>k in questions && (v===1||v===0)?esc(t(v?'Sí':'No')):plain(Array.isArray(v)?v.join(', '):String(v??''));
    return Object.entries(r.changes).map(([k,v])=>`<p><strong>${esc(fields[k])}</strong> · ${show(k,r.previous[k])} → ${show(k,v)}</p>`).join('');
}

function completionForm(p){
    const missing=new Set(p.missing_fields);
    if(!missing.size)return '';
    const need=k=>missing.has(k);
    const photo=(key,label)=>need(key)?`<label><span>${label}</span>
        <input required type="file" name="${key}" accept="image/jpeg,image/png,image/webp"></label>`:'';
    return `<section><h2 class="flag">Completa tu ficha personal al iniciar sesión por primera vez</h2>
        <form data-complete autocomplete="off"><div class="hire-grid">
        ${need('identity')?`<label><span>${names.identity}</span><input required name="identity" maxlength="64"></label>`:''}
        ${photo('front','Foto de Cédula de Identidad')}${photo('portrait','Foto del empleado')}
        ${need('email')?'<label>Email<input required type="email" name="email" maxlength="254"></label>':''}
        ${need('residence_state')?`<label><span>${names.residence_state}</span><select required name="residence_state">
            <option value="">—</option>${regions(p.country).map(s=>`<option translate="no" value="${s}">${s}</option>`).join('')}</select></label>`:''}
        </div>
        ${need('power_backup')?`<fieldset><legend>${names.power_backup}</legend>
            ${power.map(k=>`<label><input type="checkbox" name="power_backup" value="${k}">${k}</label>`).join('')}
            <label><input type="checkbox" data-other> Otro</label></fieldset>`:''}
        ${need('power_backup')||need('power_backup_other')?`<label ${need('power_backup')?'hidden':''}>Otro
            <input name="power_backup_other" required maxlength="120" ${need('power_backup')?'disabled':''}></label>`:''}
        ${save}</form></section>`;
}

function bindCompletion(root,form){
    const other=form.querySelector('[data-other]');
    if(other)form.querySelector('fieldset').onchange=({target})=>{
        for(const box of form.querySelectorAll('fieldset input')){
            if(target.checked&&box!==target&&(target.value==='Ninguno'||box.value==='Ninguno'))box.checked=false;
        }
        const text=form.elements.power_backup_other;
        text.disabled=text.parentElement.hidden=!other.checked;
    };
    bind(form,async data=>{
        const body=new FormData(form);
        if(body.has('identity')){
            const identity=cleanIdentity(body.get('identity'));
            if(!identity)throw Error(t('Use 4 a 48 letras o dígitos. Se eliminan espacios, puntos, comas y guiones.'));
            body.set('identity',identity);
        }
        if(other&&!other.checked&&!body.has('power_backup'))throw Error(t('Selecciona un método de respaldo eléctrico.'));
        await post(portal+'complete-profile',body);
        form.reset();
        await personal(root);
    });
}

async function personal(root){
    if(state.user.must_change_password)return password(root,true);
    const p=await api(portal+'me');
    const statuses={pending:'En revisión',approved:'Aprobada',rejected:'Rechazada',canceled:'Cancelada'};
    root.innerHTML=`<div class="hire-row"><h1>Mi ficha personal</h1><button data-password>Cambiar contraseña</button></div>
        ${completionForm(p)}
        ${p.read_only?`<strong class="flag"><span>Consulta de nómina hasta (VE)</span> · ${plain(formatDate(p.portal_access_until))}</strong>`:p.last_day?`<strong class="flag"><span>Baja registrada. Último día de acceso en Venezuela</span> · ${p.last_day} · <span>El acceso termina al día siguiente.</span></strong>`:''}
        <section><div class="hire-row"><h2>${plain(p.number)} · ${plain(p.full_name)}</h2>${countries[p.country]}
        ${p.has_portrait?'<button data-photo>Foto del empleado</button>':'<small>Sin foto</small>'}
        </div><p><span>Equipo</span> · ${plain(p.team_name)} · <span>Líder</span> · ${plain(p.lead_name)}
        · <span>Fecha de contratación</span> · ${plain(p.confirmed_at?formatDate(p.confirmed_at):'—')}</p><p>${plain(p.contact_phone)} · ${plain(p.email)} · ${plain(p.residence_state)}</p>
        ${p.country==='ve'?`<p>Binance ID · ${plain(p.payout_account)}</p>`:''}</section>
        ${p.read_only||p.missing_fields.length?'':`<section><h2>Solicitar cambios</h2>${editor(p)}</section>`}
        <section><h2>Mis solicitudes</h2>${p.requests.map(r=>`<article><b>${statuses[r.status]}</b> · ${formatDate(r.created_at)}
        ${changes(r)}${plain(r.review_note)} ${!p.read_only&&r.status==='pending'?`<button data-cancel="${esc(r.id)}">Retirar solicitud</button>`:''}</article>`).join('')}</section><p role="alert"></p>`;
    const receipts=document.createElement('section');
    root.lastElementChild.before(receipts);
    import('../pages/payroll.js').then(m=>m.personal(receipts),()=>{
        receipts.innerHTML='<p>Sistema actualizado, recargue la página</p><button type="button">Recargar</button>';
        receipts.querySelector('button').onclick=()=>location.reload();
    });
    root.querySelector('[data-password]').onclick=()=>password(root,false);
    if(p.has_portrait)root.querySelector('[data-photo]').onclick=()=>attachments(root,p,true);
    const completion=root.querySelector('[data-complete]');
    if(completion)bindCompletion(root,completion);
    else if(!p.read_only){
        const photo=mountCapture(root,api);
        onEdit(root,p,async (changes,capture_id)=>{
            await post(portal+'change-requests',{changes,confirmed:'payout_account' in changes,capture_id});
            await personal(root);
        },photo);
    }
    const cancel=root.querySelector('[data-cancel]');
    if(cancel)cancel.onclick=async()=>{
        try{await post(portal+'change-requests/'+cancel.dataset.cancel+'/cancel');await personal(root);}
        catch(err){root.lastElementChild.textContent=err.message;}
    };
}

function attachments(root,p,self=false){
    const d=popup(root,'<section data-docs></section>');
    const fields=self?['portrait']:['portrait','resume'];
    if(!self&&state.user.role==='admin')fields.push('front','identity');
    preview(d,{id:p.id,preview_fields:fields});
    if(self)d.querySelector('[data-preview=portrait]').click();
}

function reviewCard(r){
    return `<article class="change-card" data-request="${esc(r.id)}"><h2>${plain(r.number)} · ${plain(r.full_name)}</h2>
        ${'payout_account' in r.changes?'<strong class="flag">Verifica el Binance ID con el titular antes de aprobar.</strong>':''}
        ${changes(r)}${plain(r.note)}
        ${r.has_photo?`<strong>Foto de verificación (VE)</strong> · ${plain(r.photo_captured_at)}
        <div class="payout-compare">
            <div><span>Foto de ficha</span><img alt="Foto de ficha" src="/api/staff/${esc(encodeURIComponent(r.profile_id))}/attachments/portrait"></div>
            <div><span>Foto de verificación</span><img alt="Foto de verificación" src="/api/staff/change-requests/${esc(encodeURIComponent(r.id))}/photo"></div>
        </div>`:''}
        <label>Motivo<input name="note" maxlength="500"></label><button data-op="approve">Aprobar</button><button data-op="reject">Rechazar</button>
        <p role="alert"></p></article>`;
}
function reviews(host,done){
    host.querySelectorAll('[data-request]').forEach(card=>{
        card.querySelectorAll('button').forEach(b=>b.onclick=async()=>{
            const action=b.dataset.op,note=card.querySelector('input').value.trim();
            try{
                if(action==='reject'&&!note)throw Error(t('Escribe el motivo.'));
                if(action==='approve'&&Array.from(card.querySelectorAll('.payout-compare img')).some(img=>!img.naturalWidth))
                    throw Error(t('Espere a que se carguen ambas fotos.'));
                card.inert=true;
                await post(staff+'change-requests/'+card.dataset.request+'/review',{action,note});
                done();
            }catch(err){card.querySelector('[role=alert]').textContent=err.message;}
            finally{card.inert=false;}
        });
    });
}

async function detail(root,id,leads,refresh){
    const path=staff+'roster/'+id;
    const p=await api(path);
    if(!root.isConnected)return;
    const active=p.binding_history.filter(b=>!b.ended_at);
    const d=popup(root,`<section><h2>${plain(p.number)} · ${plain(p.full_name)} · ${countries[p.country]}</h2>
        <p data-recruiter-name><span>Reclutador</span> · ${plain(p.recruiter_name)}</p>
        ${warning(p.blacklist_alert)}${activity(p)}
        <button data-files>Ver adjuntos</button> ${state.user.role==='admin'?'<button data-documents>Documentos</button>':''}
        ${p.requests.map(reviewCard).join('')}
        ${editor(p,leads)}</section><section><h2>Acceso personal</h2>
        ${p.expired?'Acceso vencido':p.portal_user_id?'<button data-op="reset-password">Restablecer contraseña</button>':p.enabled?'<button data-op="portal">Crear cuenta personal</button>':''}
        ${p.resigned_at&&p.portal_user_id&&p.portal_access_until&&!p.expired?'<button class="danger" data-op="revoke-access">Finalizar acceso ahora</button>':''}
        ${p.resigned_at?plain(p.resign_reason):'<label>Motivo<input name="reason" maxlength="500"></label><button class="danger" data-op="resign">Registrar baja</button>'}
        </section>`);
    const done=()=>{d.close();refresh();};
    onEdit(d,p,async changes=>{await api(path,{method:'PUT',body:{revision:p.revision,...changes}});done();});
    d.querySelector('[data-files]').onclick=()=>attachments(d,p);
    const docs=d.querySelector('[data-documents]');
    if(docs)docs.onclick=async()=>{
        const viewer=state.user;
        try{
            const {openStaffDocuments}=await import('./documents.js');
            if(d.open&&state.user===viewer)await openStaffDocuments(d,{...p,bindings:active},viewer);
        }catch(err){d.lastElementChild.textContent=err.message;}
    };
    reviews(d,done);
    d.querySelectorAll('section > [data-op]').forEach(b=>b.onclick=async()=>{
        const op=b.dataset.op;
        let data={},url=path+'/'+op;
        try{
            if(op==='reset-password'&&!confirm(t('¿Restablecer a 123456, cerrar la sesión y exigir una nueva contraseña al ingresar?')))return;
            if(op==='resign'){
                data={reason:d.querySelector('[name=reason]').value.trim(),revision:p.revision,account_ids:active.map(x=>x.account_id).sort((a,b)=>a-b)};
                if(!data.reason)throw Error(t('Escribe el motivo.'));
                if(!confirm(t('Se desvinculan de inmediato las cuentas indicadas. Acceso personal hasta el día 10 del mes siguiente. El historial se conserva permanentemente y no se puede eliminar. ¿Continuar?')+'\n'+(active.map(x=>x.username).join(', ')||'—')))return;
            }
            if(op==='revoke-access'&&!confirm(t('¿Cerrar el acceso ahora? Se conserva el historial y no se añade a la lista de bloqueo.')))return;
            b.disabled=true;
            await post(url,data);done();
        }catch(err){d.lastElementChild.textContent=err.message;b.disabled=false;}
    });
}

const workNames=p=>plain(p.accounts.map(a=>a.username).join(', '));
function leadResign(root,p,refresh){
    const d=popup(root,`<h2 data-dismiss-title>Registrar baja</h2>
        <p>${plain(p.number)} · ${plain(p.full_name)}</p>
        <p><span>Cuentas de trabajo</span> · ${workNames(p)}</p>
        <p class="flag">La baja es inmediata. Se desvinculan las cuentas, se cambian sus contraseñas y se cierran sus sesiones.</p>
        <p>Solo se podrá consultar la nómina durante 7 días. No se añade a la lista de bloqueo. Para volver, se requiere un nuevo ingreso.</p>
        <form data-dismiss-form><label><span data-dismiss-reason>Motivo</span>
        <input name="reason" required maxlength="500" autocomplete="off"></label>
        <p role="alert"></p><button type="submit" class="danger">Confirmar baja</button></form>`);
    bind(d.querySelector('form'),async({reason})=>{
        if(!reason.trim())throw Error(t('Indique el motivo de la baja.'));
        await post(staff+'lead-roster/'+encodeURIComponent(p.id)+'/resign',{
            revision:p.revision,reason:reason.trim(),account_ids:p.accounts.map(a=>a.account_id)
        });
        d.close();
        await refresh();
    });
}

const counters={password_pending:'Cambio de clave pendiente',identity_missing:'Sin documento ID',active:'Activos',resigned:'Baja',pending:'Solicitudes de cambio',payout_empty:'Sin Binance ID',portal_missing:'Sin cuenta personal'};
function table(profiles,lead){
    if(!profiles.length)return '<p>Sin resultados</p>';
    const columns=['Número de empleado','Nombre','País',...lead?['Fecha de contratación (VE)','Cuentas de trabajo']:['Líder','Reclutador',...Object.values(milestones)],'Telefono','Estado',
        ...lead?['Acciones']:['Binance ID','Acceso personal','Solicitudes','Acciones']];
    return `<div class="roster-scroll"><table><thead><tr>${columns.map(c=>`<th>${c}</th>`).join('')}</tr></thead><tbody>
        ${profiles.map(p=>`<tr data-person="${esc(p.id)}" class="${p.password_pending||p.identity_missing?'staff-incomplete':''}">
            <td>${plain(p.number)}</td><td>${plain(p.full_name)}
            ${p.password_pending?'<strong class="staff-todo" data-password-pending>Sin cambiar clave</strong>':''}
            ${p.identity_missing?'<strong class="staff-todo" data-identity-missing>Sin ID</strong>':''}
            ${lead?'':warning(p.blacklist_alert)}</td><td>${countries[p.country]}</td>
            ${lead?`<td>${plain(p.confirmed_at)}</td><td>${workNames(p)}</td>`:`<td>${plain(p.lead_name)}</td><td>${plain(p.recruiter_name)}</td><td>${plain(p.training_issued_at)}</td><td>${plain(p.confirmed_at)}</td>`}
            <td>${plain(p.contact_phone)} ${lead&&p.contact_phone?'<button data-copy>Copiar teléfono</button>':''}</td>
            <td><span>${p.enabled?'En plantilla':'Baja'}</span>
                ${lead&&p.resigned_at?`<br>${plain(p.resigned_at)}<div class="lead-reason">${plain(p.resign_reason)}</div>`:''}</td>
            ${lead?`<td>${p.enabled&&!p.resigned_at?'<button class="danger" data-lead-resign>Registrar baja</button>':'—'}</td>`:`<td>${plain(p.payout_account)} ${p.payout_account?'<button data-copy>Copiar</button>':''}</td>
            <td>${p.expired?'Acceso vencido':!p.portal_user_id?'Sin crear':p.last_day?`<span>Acceso hasta</span> ${p.last_day}`:p.must_change_password?'Cambio obligatorio':'Creado'}</td>
            <td>${p.pending?'Pendiente':'—'}</td>
            <td><button data-manage>Gestionar</button> <button data-files>Ver adjuntos</button></td>`}</tr>`).join('')}
        </tbody></table></div>`;
}

export async function mount(container,page){
    container.innerHTML='<div class="hire roster"></div>';
    const root=container.firstElementChild;
    if(page==='my-profile')return personal(root);
    const lead=page==='lead-staff';
    const requestedTeam=new URLSearchParams(location.hash.split('?')[1]).get('bindings');
    const shortcut=!lead && /^[1-9]\d*$/.test(requestedTeam);
    if(shortcut)history.replaceState(history.state,'','#/staff-roster');
    root.innerHTML=`${lead?'<h1 data-lead-title>Mi equipo</h1><p>Solo empleados a tu cargo · Hora de Venezuela</p><p role="status"></p>':'<h1>Nómina de empleados</h1>'}
        <form><div class="hire-actions">
        ${!lead&&state.user.role==='admin'?'<label>Equipo<select name="team_id"></select></label>':''}
        ${lead?'<button type="button" data-work>Cuentas de trabajo</button>':`<button type="button" data-tab="list"><span>Nómina</span></button>
        <button type="button" data-tab="queue"><span>Solicitudes de cambio</span> <b data-badge>0</b></button>
        ${canEditCodes(state.user)?'<button type="button" data-lead-codes disabled>Códigos de líderes</button>':''}
        <button type="button" data-work>Cuentas de trabajo</button>`}</div>
        <div data-warnings></div><div data-summary></div>
        <div data-filters class="hire-actions">
        ${select('status','Estado',{all:'Todos',active:'En plantilla',resigned:'Baja'},'active')}
        ${select('identity','Documento ID',{all:'Todos',missing:'Sin documento ID'})}
        ${lead?select('portal','Acceso personal',{all:'Todos',must_change:'Cambio de clave pendiente'}):select('country','País',{all:'Todos',...countries})+
            '<label>Líder<select name="lead_id"></select></label>'+
            '<label><span>Reclutador</span><select name="recruiter_id"></select></label>'+
            select('payout','Binance ID',{all:'Todos',filled:'Registrado',empty:'Sin registrar'})+
            select('portal','Acceso personal',{all:'Todos',created:'Creado',missing:'Sin crear',must_change:'Cambio obligatorio',expired:'Acceso vencido'})+
            select('pending','Solicitudes',{all:'Todos',yes:'Pendiente'})}
        <label>Buscar<input type="search" name="q"></label><button class="primary">Consultar</button>
        <button type="button" data-reset>Restablecer</button>
        ${lead?'':'<button type="button" data-import hidden>Importar empleados</button><button type="button" data-export hidden>Exportar nómina</button>'}</div></form>
        <p role="alert"></p><div data-results></div>`;
    const form=root.querySelector('form'),area=root.querySelector('[data-results]'),error=root.querySelector('[role=alert]');
    const fields=form.elements,download=form.querySelector('[data-export]');
    if(shortcut&&fields.team_id)fields.team_id.add(new Option(requestedTeam,requestedTeam));
    let generation=0,queue=false;
    function reset(status='active'){
        for(const k of ['country','lead_id','recruiter_id','payout','portal','identity','pending'])if(fields[k])fields[k].value='all';
        fields.status.value=status;
        fields.q.value='';
    }
    function summary(data){
        const {team_summary:counts}=data;
        form.querySelector('[data-badge]').textContent=counts.pending;
        form.querySelector('[data-warnings]').innerHTML=warningBar(data.summary.blacklist_count);
        const bar=form.querySelector('[data-summary]');
        bar.innerHTML=Object.entries(counters).map(([k,label])=>`<button type="button" data-count="${k}" class="${counts[k]&&['password_pending','identity_missing'].includes(k)?'staff-todo':''}"><span>${label}</span><b>${counts[k]}</b></button>`).join('');
        bar.querySelectorAll('button').forEach(b=>b.onclick=()=>{
            const key=b.dataset.count;
            reset('all');
            queue=key==='pending';
            if(key==='active'||key==='resigned')fields.status.value=key;
            if(key==='payout_empty')fields.payout.value='empty';
            if(key==='password_pending')fields.portal.value='must_change';
            if(key==='identity_missing')fields.identity.value='missing';
            if(key==='portal_missing')fields.portal.value='missing';
            load();
        });
    }
    async function load(n=1){
        const seq=++generation;
        const valid=()=>seq===generation&&root.isConnected;
        const params=new URLSearchParams(new FormData(form));
        params.set('page',n);
        form.querySelector('[data-filters]').hidden=queue;
        form.querySelectorAll('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',(b.dataset.tab==='queue')===queue));
        const upload=form.querySelector('[data-import]');
        const codes=form.querySelector('[data-lead-codes]');
        if(codes)codes.disabled=true;
        if(download)download.hidden=upload.hidden=true;
        area.replaceChildren();
        if(lead)root.querySelector('[role=status]').textContent='';
        error.textContent='';
        try{
            const data=await api(staff+(lead?'lead-roster':'roster')+'?'+params);
            if(!valid())return;
            const {profiles,leads}=data;
            if(!lead){
                const {team_id,lead_id}=fields;
                if(team_id)team_id.replaceChildren(...data.teams.map(r=>new Option(r.username,r.id,false,r.id===data.team_id)));
                lead_id.replaceChildren(new Option(t('Todos'),'all'),new Option(t('Sin asignar'),'unassigned'),...leads.map(r=>new Option(r.username,r.id)));
                lead_id.value=params.get('lead_id')||'all';
                const rh=fields.recruiter_id;
                rh.replaceChildren(new Option(t('Todos los reclutadores'),'all'),...data.recruiters.map(r=>{
                    const option=new Option(`${r.name} (ID ${r.id})`,r.id);
                    option.translate=false;
                    return option;
                }));
                rh.value=params.get('recruiter_id')||'all';
                if(codes&&data.team_id){
                    codes.disabled=false;
                    codes.onclick=()=>{
                        const dialog=popup(root,'<h2>Códigos de líderes</h2><section data-editor></section>');
                        codeEditor(dialog.querySelector('[data-editor]'),data.team_id);
                    };
                }
                summary(data);
                if(queue){
                    const {requests}=await api(staff+'change-requests?team_id='+data.team_id);
                    if(!valid())return;
                    area.innerHTML=requests.map(reviewCard).join('')||'<p>Sin resultados</p>';
                    reviews(area,()=>load());
                    return;
                }
                params.set('team_id',data.team_id);
                upload.hidden=false;
                upload.onclick=()=>importDialog(root,{
                    title:'Importar empleados',
                    fields:`<button type="button" data-template>1. Descargar plantilla actual</button>
                        <p>2. Complete y suba la plantilla con hasta 500 empleados.</p>`,
                    template:()=>downloadSheet(staff+'roster/import-template?team_id='+data.team_id,'plantilla_empleados.xlsx'),
                    url:staff+'roster/import?team_id='+data.team_id,
                    notice:(box,r)=>{
                        box.innerHTML=warningBar(r.blacklist_alerts.length)+r.blacklist_alerts.map(hit=>
                            `<div><span>Fila</span> ${Number(hit.row)} ${warning(hit)}</div>`).join('');
                    },
                    summary:r=>[t('Empleados importados')+' · '+r.imported_count,
                        t('Contraseña inicial 123456. Cambio obligatorio al iniciar sesión.'),
                        ...r.items.map(p=>p.number+' · '+p.full_name)].join('\n'),
                    refresh:()=>{reset();return load();}
                });
                download.hidden=!data.can_export;
                download.onclick=async()=>{
                    download.disabled=true;
                    try{
                        const res=await fetch(staff+'roster/export?'+params,{cache:'no-store',headers:{'X-Work-User':String(state.user.id)}});
                        if(!res.ok)throw Error(t('No se pudo exportar la nómina.'));
                        const blob=await res.blob();
                        if(!valid())return;
                        const a=document.createElement('a');
                        a.href=URL.createObjectURL(blob);
                        a.download='nomina.xlsx';
                        a.click();
                        setTimeout(()=>URL.revokeObjectURL(a.href),30000);
                    }catch(err){error.textContent=err.message;}
                    finally{download.disabled=false;}
                };
            }
            area.innerHTML=`<p><span>Total</span> ${data.filtered_total??profiles.length}</p>${table(profiles,lead)}
                ${n>1?'<button data-prev>Anterior</button>':''} ${!lead&&data.filtered_total>n*data.page_size?'<button data-next>Siguiente</button>':''}`;
            area.querySelectorAll('[data-person]').forEach((row,i)=>{
                const p=profiles[i],copy=row.querySelector('[data-copy]');
                if(copy)copy.onclick=async()=>{
                    try{await navigator.clipboard.writeText(lead?p.contact_phone:p.payout_account);copy.textContent=t('Copiado');}
                    catch(err){error.textContent=err.message;}
                };
                if(lead){
                    const button=row.querySelector('[data-lead-resign]');
                    if(button)button.onclick=()=>leadResign(root,p,async()=>{
                        fields.status.value='resigned';
                        await load();
                        root.querySelector('[role=status]').textContent=t('Baja registrada.');
                    });
                    return;
                }
                row.querySelector('[data-files]').onclick=()=>attachments(root,p);
                row.querySelector('[data-manage]').onclick=async()=>{
                    try{await detail(root,p.id,leads,()=>load(n));}
                    catch(err){error.textContent=err.message;}
                };
            });
            for(const [key,delta] of [['prev',-1],['next',1]]){
                const b=area.querySelector('[data-'+key+']');
                if(b)b.onclick=()=>load(n+delta);
            }
        }catch(err){if(valid())error.textContent=err.message;}
    }
    form.querySelector('[data-work]').onclick=async()=>{
        const viewer=state.user;
        try{
            const {openStaff}=await import('./directory.js');
            if(root.isConnected&&viewer===state.user){
                const dialog=openStaff(fields.team_id?.value);
                if(lead)dialog.addEventListener('close',()=>load(),{once:true});
            }
        }catch(e){error.textContent=e.message;}
    };
    if(!lead){
        form.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{queue=b.dataset.tab==='queue';load();});
    }
    form.querySelector('[data-reset]').onclick=()=>{reset();load();};
    form.onsubmit=e=>{e.preventDefault();load();};
    form.onchange=e=>{
        if(e.target.name==='team_id')reset();
        if(e.target.tagName==='SELECT')load();
    };
    await load();
    if(shortcut&&root.isConnected&&String(fields.team_id?.value||state.user?.id)===requestedTeam)
        form.querySelector('[data-work]').click();
}
