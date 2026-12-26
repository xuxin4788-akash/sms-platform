import {schedule} from './schedule.js';
import {mountCapture} from './capture.js';
import {canEditCodes,codeEditor,warning,warningBar} from './workbench.js';
import {downloadSheet,importDialog} from '../core/spreadsheet.js';
import {api} from '../core/api.js';
import {state,language} from '../core/state.js';
import {escapeHtml,formatDate} from '../core/format.js';
import {names,questions,regions,power,cleanIdentity} from './application.js';
import {preview,showPdf} from './preview.js';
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
    return Object.entries(milestones).map(([key,title])=>state.user.staff_roster
        ?`<label><span>${title}</span><input type="datetime-local" step="1" name="${key}" value="${esc((p[key]||'').replace(' ','T'))}"></label>`
        :`<div><span>${title}</span><br>${plain(p[key])}</div>`).join('');
}

function editor(p,leads){
    const options=Object.fromEntries(regions(p.country).map(k=>[k,k]));
    return `<form data-edit autocomplete="off">
        <div class="hire-grid">
        ${milestoneFields(p)}
        <label>Nombre completo<input name="full_name" value="${esc(p.full_name)}" required maxlength="100"></label>
        ${select('lead_id','Líder',{'':'Sin asignar',...people(leads)},p.lead_id||'')}
        <label>Telefono<input type="tel" name="contact_phone" value="${esc(p.contact_phone)}"></label>
        <label>Email<input type="email" name="email" value="${esc(p.email)}"></label>
        ${select('residence_state',names.residence_state,{'':'—',...options},p.residence_state)}
        <label>Notas<textarea name="notes" maxlength="500">${esc(p.notes)}</textarea></label>
        ${p.country==='ve'?`<p>Binance ID · ${plain(p.payout_account)}</p>`:payField(p)}</div>
        <p class="flag">${verify}</p>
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
        for(const key of Object.keys(milestones)){
            if(!(key in data))continue;
            const value=data[key].replace('T',' ');
            data[key]=value.length===16?value+':00':value;
        }
        for(const k of Object.keys(questions))data[k]=data[k]===''?null:Number(data[k]);
        const changes=Object.fromEntries(Object.entries(data).filter(([k,v])=>JSON.stringify(p[k]??'')!==JSON.stringify(v??'')));
        if(!Object.keys(changes).length)throw Error(t('Sin cambios'));
        if('payout_account' in changes&&!confirm(t(verify)))return;
        await send(changes);
    });
}
const fields={...names,full_name:'Nombre completo',front:'Frente de cédula',portrait:'Foto del empleado',resume:'CV',payout_account:'Binance ID'};
const correctionKeys=['full_name','identity','front','portrait','resume','contact_phone','email','residence_state','power_backup','payout_account',...Object.keys(questions)];
const kinds={first_complete:'Completar ficha',correction:'Corrección solicitada',self_change:'Solicitud del empleado'};
const uploads=['portrait','front','resume'];
const proposed=r=>[...Object.keys(r.changes),...r.attachment_fields,...r.has_identity_change?['identity']:[]];
function changes(r){
    const show=(k,v)=>k in questions && (v===1||v===0)?esc(t(v?'Sí':'No')):plain(Array.isArray(v)?v.join(', '):String(v??''));
    return proposed(r).map(k=>`<p><strong>${esc(fields[k])}</strong> · ${k in r.changes?show(k,r.previous[k])+' → '+show(k,r.changes[k]):'<span>Adjunto para revisión</span>'}</p>`).join('');
}

function employeeForm(p){
    if(!p.can_edit)return '';
    if(p.pending_request){
        const pending=p.pending_request;
        return `<section class="staff-review" data-awaiting><strong>Solicitud enviada. Espera la revisión del administrador.</strong>
            <p>${proposed(pending).map(k=>`<span>${esc(fields[k])}</span>`).join(' · ')}</p>
            <button data-cancel="${esc(pending.id)}">Retirar solicitud</button><p role="alert"></p></section>`;
    }
    const order=p.active_correction,first=!order&&p.missing_fields.length>0;
    const keys=order?order.fields:first?p.missing_fields:correctionKeys.filter(k=>!['identity','front'].includes(k));
    const rejected=first&&p.rejected_completion;
    const values={...p,...rejected?.changes};
    const required=first||order?'required':'';
    const control=k=>{
        const label=esc(fields[k]);
        if(uploads.includes(k))return `<label><span>${label}</span><input type="file" name="${k}" ${required} accept="image/jpeg,image/png,image/webp${k==='resume'?',application/pdf':''}"></label>`;
        if(k in questions)return select(k,label,{'':'—',1:'Sí',0:'No'},values[k]??'');
        if(k==='residence_state')return select(k,label,{'':'—',...Object.fromEntries(regions(p.country).map(s=>[s,s]))},values[k]);
        if(k==='power_backup')return `<fieldset><legend>${label}</legend>${power.map(v=>`<label><input type="checkbox" name="power_backup" value="${esc(v)}" ${values.power_backup.includes(v)?'checked':''}>${esc(v)}</label>`).join('')}</fieldset>`;
        if(k==='payout_account')return payField(p,true)+`<p class="flag">${verify}</p>`+(p.country==='ve'?`<p>${payoutInfo}</p><div data-capture>
            <button type="button" data-direct>Usar cámara</button><button type="button" data-scan>Escanear con el móvil</button>
            <div data-viewfinder aria-live="polite"></div></div>`:'');
        return `<label><span>${label}</span><input name="${k}" type="${k==='email'?'email':'text'}" maxlength="${({identity:64,full_name:100,power_backup_other:120,email:254})[k]||64}" value="${k==='identity'?'':esc(values[k])}" ${k==='power_backup_other'&&keys.includes('power_backup')?'':required}></label>`;
    };
    const heading=order?`<h2 class="flag">El administrador solicita corregir o completar estos datos.</h2>${plain(order.reason)}`:
        first?`<h2 class="flag">Completa tu ficha personal al iniciar sesión por primera vez</h2>${rejected?plain(rejected.review_note):''}`:
        '<h2>Solicitar cambios</h2><p>Solo puedes cambiar el documento y su foto por solicitud del administrador.</p>';
    return `<section class="${order?'staff-todo':''}">${heading}<p>Los cambios se aplicarán tras la aprobación del administrador.</p>
        <form ${first?'data-complete':order?'data-correction':'data-edit'} autocomplete="off"><div class="hire-grid">
        ${keys.map(control).join('')}${keys.includes('power_backup')?control('power_backup_other'):''}
        ${!order&&!first?'<label>Comentario<textarea name="note" maxlength="500"></textarea></label>':''}</div>${save}</form></section>`;
}

function bindEmployee(root,p){
    const form=root.querySelector('[data-complete],[data-correction],[data-edit]');
    if(!form)return;
    const camera=mountCapture(form,api),self=form.hasAttribute('data-edit');
    const boxes=form.querySelectorAll('[name=power_backup]');
    for(const input of boxes)input.onchange=()=>{
        if(input.checked)for(const other of boxes)if(other!==input&&(input.value==='Ninguno'||other.value==='Ninguno'))other.checked=false;
    };
    bind(form,async data=>{
        const body=new FormData(),note=data.note,repeat=data.repeat_payout;
        delete data.note;
        delete data.repeat_payout;
        for(const k of uploads){
            if(data[k]?.name)body.set(k,data[k]);
            delete data[k];
        }
        if('identity' in data){
            data.identity=cleanIdentity(data.identity);
            if(!data.identity)throw Error(t('Use 4 a 48 letras o dígitos. Se eliminan espacios, puntos, comas y guiones.'));
        }
        if(boxes.length)data.power_backup=new FormData(form).getAll('power_backup');
        for(const k of Object.keys(questions))if(k in data)data[k]=data[k]===''?null:Number(data[k]);
        if(self)for(const k of Object.keys(data))if(JSON.stringify(p[k]??'')===JSON.stringify(data[k]??''))delete data[k];
        if(!Object.keys(data).length&&uploads.every(k=>!body.has(k)))throw Error(t('Sin cambios'));
        const payload={changes:data,note};
        if('payout_account' in data){
            if(data.payout_account!==repeat)throw Error(t('Los ID de Binance no coinciden.'));
            if(p.country==='ve'){
                payload.capture_id=camera();
                if(!data.payout_account||!payload.capture_id)throw Error(t('Verifica el ID y toma una foto.'));
            }else if(!data.payout_account)throw Error(t('Verifica el Binance ID.'));
            if(!confirm(t(verify)))return;
            payload.confirmed=true;
        }
        body.set('payload',JSON.stringify(payload));
        const path=self?'change-requests':p.active_correction?'corrections/'+encodeURIComponent(p.active_correction.id)+'/submit':'complete-profile';
        await post(portal+path,body);
        await personal(root);
    });
}

async function personal(root){
    if(state.user.must_change_password)return password(root,true);
    const p=await api(portal+'me');
    const statuses={pending:'En revisión',approved:'Aprobada',rejected:'Rechazada',canceled:'Cancelada'};
    root.innerHTML=`<div class="hire-row"><h1>Mi ficha personal</h1><button data-password>Cambiar contraseña</button></div>
        ${employeeForm(p)}
        ${p.read_only?`<strong class="flag"><span>Consulta de nómina hasta (VE)</span> · ${plain(formatDate(p.portal_access_until))}</strong>`:p.last_day?`<strong class="flag"><span>Baja registrada. Último día de acceso en Venezuela</span> · ${esc(p.last_day)} · <span>El acceso termina al día siguiente.</span></strong>`:''}
        <section><div class="hire-row"><h2>${plain(p.number)} · ${plain(p.full_name)}</h2>${countries[p.country]}
        ${p.has_portrait?'<button data-photo>Foto del empleado</button>':'<small>Sin foto</small>'}
        </div><p><span>Equipo</span> · ${plain(p.team_name)} · <span>Líder</span> · ${plain(p.lead_name)}
        · <span>Fecha de contratación</span> · ${plain(p.confirmed_at?formatDate(p.confirmed_at):'—')}</p><p>${plain(p.contact_phone)} · ${plain(p.email)} · ${plain(p.residence_state)}</p>
        ${p.country==='ve'||p.payout_account?`<p>Binance ID · ${plain(p.payout_account)}</p>`:''}</section>
        <section><h2>Mis solicitudes</h2>${p.requests.map(r=>`<article><strong>${esc(kinds[r.request_kind])}</strong> · <b>${esc(statuses[r.status])}</b> · ${plain(formatDate(r.created_at))}
        ${changes(r)}${plain(r.note)} ${plain(r.review_note)}</article>`).join('')}</section><p role="alert"></p>`;
    const receipts=document.createElement('section');
    root.lastElementChild.before(receipts);
    import('../pages/payroll.js').then(m=>m.personal(receipts),()=>{
        receipts.innerHTML='<p>Sistema actualizado, recargue la página</p><button type="button">Recargar</button>';
        receipts.querySelector('button').onclick=()=>location.reload();
    });
    root.querySelector('[data-password]').onclick=()=>password(root,false);
    if(p.has_portrait)root.querySelector('[data-photo]').onclick=()=>attachments(root,p,true);
    bindEmployee(root,p);
    const cancel=root.querySelector('[data-cancel]');
    if(cancel)cancel.onclick=async()=>{
        cancel.disabled=true;
        try{await post(portal+'change-requests/'+encodeURIComponent(cancel.dataset.cancel)+'/cancel');await personal(root);}
        catch(err){cancel.disabled=false;cancel.parentElement.querySelector('[role=alert]').textContent=err.message;}
    };
}

function attachments(root,p,self=false){
    const d=popup(root,'<section data-docs></section>');
    const fields=self?['portrait']:['portrait','resume'];
    if(!self)fields.push('front','identity','back');
    preview(d,{id:p.id,preview_fields:fields});
    if(self)d.querySelector('[data-preview=portrait]').click();
}

function checkboxes(selected=[]){
    return `<div class="hire-grid">${correctionKeys.map(k=>`<label><input type="checkbox" name="fields" value="${k}" ${selected.includes(k)||k==='power_backup'&&selected.includes('power_backup_other')?'checked':''}><span>${esc(fields[k])}</span></label>`).join('')}</div>`;
}
const checked=host=>Array.from(host.querySelectorAll('[name=fields]:checked'),input=>input.value);
function correction(p){
    if(p.active_correction){
        const order=p.active_correction;
        return `<section><strong class="staff-todo">Corrección pendiente</strong> ${plain(formatDate(order.created_at))}<p>${plain(order.reason)}</p>
            ${order.fields.map(k=>`<span>${esc(fields[k])}</span>`).join(' · ')}
            <button data-cancel-order>Cancelar solicitud de corrección</button></section>`;
    }
    if(!p.enabled||p.resigned_at||p.requests.length)return '';
    return `<details><summary>Solicitar corrección</summary><form data-order>${checkboxes()}
        <label>Motivo<input name="order_reason" required maxlength="500"></label>${save}</form></details>`;
}

function reviewCard(r){
    const id=esc(encodeURIComponent(r.id)),pid=esc(encodeURIComponent(r.profile_id));
    const portrait=r.attachment_fields.includes('portrait')?'change-requests/'+id:pid;
    return `<article class="change-card" data-request="${id}" data-profile="${pid}"><h2>${plain(r.number)} · ${plain(r.full_name)}</h2>
        <strong>${esc(kinds[r.request_kind])}</strong> ${r.correction_reason?plain(r.correction_reason):''}
        ${warning(r.blacklist_alert)}
        ${'payout_account' in r.changes?'<strong class="flag">Verifica el Binance ID con el titular antes de aprobar.</strong>':''}
        ${changes(r)}${plain(r.note)}
        ${r.has_identity_change?'<button data-proposed-id>Ver documento propuesto</button><output translate="no"></output>':''}
        ${r.attachment_fields.map(k=>`<details data-compare="${esc(k)}"><summary>${esc(fields[k])}</summary>
            <div class="change-pair"><div><b>Actual</b><div data-current></div></div><div><b>Propuesto</b><div data-new></div></div></div></details>`).join('')}
        ${r.has_photo?`<strong>Foto de verificación (VE)</strong> · ${plain(r.photo_captured_at)}
        <div class="payout-compare">
            <div><span>${r.attachment_fields.includes('portrait')?'Propuesto':'Foto de ficha'}</span><img alt="Foto de ficha" src="/api/staff/${portrait}/attachments/portrait"></div>
            <div><span>Foto de verificación</span><img alt="Foto de verificación" src="/api/staff/change-requests/${id}/photo"></div>
        </div>`:''}
        <label>Motivo<input name="note" maxlength="500"></label><button data-op="approve">Aprobar</button><button data-op="reject">Rechazar</button>
        <details ${r.request_kind==='self_change'?'':'open'}><summary>Solicitar corrección</summary>${checkboxes(proposed(r))}
        <button data-op="return">Rechazar y solicitar corrección</button></details>
        <p role="alert"></p></article>`;
}

async function showFile(host,url){
    const viewer=state.user,dialog=host.closest('dialog'),controller=new AbortController();
    let src;
    const observer=new MutationObserver(()=>{
        if(!host.isConnected)dispose();
    });
    function dispose(){
        observer.disconnect();
        dialog?.removeEventListener('close',dispose);
        window.removeEventListener('pagehide',dispose);
        controller.abort();
        if(src)URL.revokeObjectURL(src);
        src=null;
    }
    function fail(){
        if(controller.signal.aborted)return;
        dispose();
        host.textContent=t('Documento no disponible.');
    }
    observer.observe(document.body,{subtree:true,childList:true});
    dialog?.addEventListener('close',dispose);
    window.addEventListener('pagehide',dispose);
    host.textContent=t('Cargando documento…');
    try{
        const response=await fetch(url,{signal:controller.signal,cache:'no-store',headers:{'X-Work-User':String(viewer.id)}});
        if(!response.ok)throw Error();
        const blob=await response.blob();
        if(controller.signal.aborted||!host.isConnected||viewer!==state.user||(dialog&&!dialog.open))return dispose();
        if(!['application/pdf','image/jpeg'].includes(blob.type))throw Error();
        src=URL.createObjectURL(blob);
        if(blob.type==='application/pdf'){
            showPdf(host,src);
            host.querySelector('iframe').onerror=fail;
            return;
        }
        const img=new Image();
        img.onload=dispose;
        img.onerror=fail;
        img.src=src;
        host.replaceChildren(img);
    }catch{fail();}
}
function reviews(host,done){
    host.querySelectorAll('[data-request]').forEach(card=>{
        const path=staff+'change-requests/'+card.dataset.request,current=staff+card.dataset.profile+'/attachments/';
        const error=card.querySelector('[role=alert]');
        card.querySelectorAll('.payout-compare img').forEach(img=>{
            img.onerror=()=>error.textContent=t('Documento no disponible.');
            if(img.complete&&!img.naturalWidth)img.onerror();
        });
        const identity=card.querySelector('[data-proposed-id]');
        if(identity)identity.onclick=async()=>{
            try{
                const viewer=state.user;
                const before=await api(current+'identity').catch(()=>null);
                const after=await api(path+'/identity');
                if(viewer===state.user)card.querySelector('output').textContent=(before?.value||'—')+' → '+after.value;
            }catch(err){error.textContent=err.message;}
        };
        card.querySelectorAll('[data-compare]').forEach(pair=>pair.ontoggle=()=>{
            if(!pair.open)return;
            pair.ontoggle=null;
            showFile(pair.querySelector('[data-current]'),current+pair.dataset.compare);
            showFile(pair.querySelector('[data-new]'),path+'/attachments/'+pair.dataset.compare);
        });
        card.querySelectorAll('[data-op]').forEach(b=>b.onclick=async()=>{
            const again=b.dataset.op==='return',action=again?'reject':b.dataset.op,note=card.querySelector('[name=note]').value.trim();
            try{
                if(action==='reject'&&!note)throw Error(t('Escribe el motivo.'));
                if(again&&!checked(card).length)throw Error(t('Selecciona al menos un campo.'));
                if(action==='approve'&&Array.from(card.querySelectorAll('.payout-compare img')).some(img=>!img.naturalWidth))
                    throw Error(t('Espere a que se carguen ambas fotos.'));
                card.inert=true;
                await post(path+'/review',{action,note,request_correction:again,correction_fields:checked(card)});
                done();
            }catch(err){error.textContent=err.message;}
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
        <button data-files>Ver adjuntos</button> ${state.user.staff_roster?'<button data-documents>Documentos</button>':''}
        ${correction(p)}${p.requests.map(reviewCard).join('')}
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
    const order=d.querySelector('[data-order]'),cancel=d.querySelector('[data-cancel-order]');
    if(order)bind(order,async data=>{
        if(!checked(order).length)throw Error(t('Selecciona al menos un campo.'));
        await post(path+'/correction',{fields:checked(order),revision:p.revision,reason:data.order_reason});
        done();
    });
    if(cancel)cancel.onclick=async()=>{
        cancel.disabled=true;
        try{await post(path+'/correction/cancel',{id:p.active_correction.id,revision:p.revision});done();}
        catch(err){cancel.disabled=false;d.lastElementChild.textContent=err.message;}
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

const counters={correction_open:'Corrección pendiente',password_pending:'Cambio de clave pendiente',identity_missing:'Sin documento ID',active:'Activos',resigned:'Baja',pending:'Solicitudes de cambio',payout_empty:'Sin Binance ID',portal_missing:'Sin cuenta personal'};
function table(profiles,lead){
    if(!profiles.length)return '<p>Sin resultados</p>';
    const columns=['Número de empleado','Nombre','País',...lead?['Fecha de contratación (VE)','Cuentas de trabajo']:['Líder','Reclutador',...Object.values(milestones)],'Telefono','Estado',
        ...lead?['Acciones']:['Binance ID','Acceso personal','Solicitudes','Acciones']];
    return `<div class="roster-scroll"><table><thead><tr>${columns.map(c=>`<th>${c}</th>`).join('')}</tr></thead><tbody>
        ${profiles.map(p=>`<tr data-person="${esc(p.id)}" class="${!lead&&p.pending?'staff-pending-review':p.password_pending||p.identity_missing||!lead&&p.correction_open?'staff-incomplete':''}">
            <td>${plain(p.number)}</td><td>${plain(p.full_name)}
            ${!lead&&p.pending?'<strong class="staff-review" data-pending-review>En revisión</strong>':!lead&&p.correction_open?'<strong class="staff-todo" data-correction-open>Corrección pendiente</strong>':''}
            ${p.password_pending?'<strong class="staff-todo" data-password-pending>Sin cambiar clave</strong>':''}
            ${p.identity_missing?'<strong class="staff-todo" data-identity-missing>Sin ID</strong>':''}
            ${lead?'':warning(p.blacklist_alert)}</td><td>${countries[p.country]}</td>
            ${lead?`<td>${plain(p.confirmed_at)}</td><td>${workNames(p)}</td>`:`<td>${plain(p.lead_name)}</td><td>${plain(p.recruiter_name)}</td><td>${plain(p.training_issued_at)}</td><td>${plain(p.confirmed_at)}</td>`}
            <td>${plain(p.contact_phone)} ${lead&&p.contact_phone?'<button data-copy>Copiar teléfono</button>':''}</td>
            <td><span>${p.enabled?'En plantilla':'Baja'}</span>
                ${lead&&p.resigned_at?`<br>${plain(p.resigned_at)}<div class="lead-reason">${plain(p.resign_reason)}</div>`:''}</td>
            ${lead?`<td>${p.enabled&&!p.resigned_at?'<button class="danger" data-lead-resign>Registrar baja</button>':'—'}</td>`:`<td>${plain(p.payout_account)} ${p.payout_account?'<button data-copy>Copiar</button>':''}</td>
            <td>${p.expired?'Acceso vencido':!p.portal_user_id?'Sin crear':p.last_day?`<span>Acceso hasta</span> ${p.last_day}`:p.must_change_password?'Cambio obligatorio':'Creado'}</td>
            <td>${p.pending?'<strong class="staff-review">En revisión</strong>':'—'}</td>
            <td>${state.user.role==='admin'&&!state.user.impersonation&&p.portal_user_id&&!p.expired?
                `<button data-impersonate="${Number(p.portal_user_id)}">Cambiar cuenta</button>`:''}<button data-manage>Gestionar</button> <button data-files>Ver adjuntos</button></td>`}</tr>`).join('')}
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
        <button type="button" data-tab="schedule">${lead?t('Horario semanal'):t('Horarios y aprobaciones')}
        ${lead?'':'<b data-duty-count>0</b>'}</button>
        ${lead?'<button type="button" data-tab="list">Mi equipo</button><button type="button" data-work>Cuentas de trabajo</button>':`<button type="button" data-tab="list"><span>Nómina</span></button>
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
            select('correction','Corrección',{all:'Todos',open:'Corrección pendiente'})+
            select('pending','Solicitudes',{all:'Todos',yes:'Pendiente'})}
        <label>Buscar<input type="search" name="q"></label><button class="primary">Consultar</button>
        <button type="button" data-reset>Restablecer</button>
        ${lead?'':'<button type="button" data-import hidden>Importar empleados</button><button type="button" data-export hidden>Exportar nómina</button>'}</div></form>
        <p role="alert"></p><div data-results></div>`;
    const form=root.querySelector('form'),area=root.querySelector('[data-results]'),error=root.querySelector('[role=alert]');
    const fields=form.elements,download=form.querySelector('[data-export]');
    if(shortcut&&fields.team_id)fields.team_id.add(new Option(requestedTeam,requestedTeam));
    let generation=0,queue=false,weekly=false;
    function reset(status='active'){
        for(const k of ['country','lead_id','recruiter_id','payout','portal','identity','pending','correction'])if(fields[k])fields[k].value='all';
        fields.status.value=status;
        fields.q.value='';
    }
    function summary(data){
        const {team_summary:counts}=data;
        form.querySelector('[data-badge]').textContent=counts.pending;
        form.querySelector('[data-warnings]').innerHTML=warningBar(data.summary.blacklist_count);
        const bar=form.querySelector('[data-summary]');
        bar.innerHTML=Object.entries(counters).map(([k,label])=>`<button type="button" data-count="${k}" class="${counts[k]&&k==='pending'?'staff-review':counts[k]&&['password_pending','identity_missing','correction_open'].includes(k)?'staff-todo':''}"><span>${label}</span><b>${counts[k]}</b></button>`).join('');
        bar.querySelectorAll('button').forEach(b=>b.onclick=()=>{
            const key=b.dataset.count;
            reset('all');
            queue=key==='pending';
            if(key==='active'||key==='resigned')fields.status.value=key;
            if(key==='payout_empty')fields.payout.value='empty';
            if(key==='password_pending')fields.portal.value='must_change';
            if(key==='identity_missing')fields.identity.value='missing';
            if(key==='correction_open')fields.correction.value='open';
            if(key==='portal_missing')fields.portal.value='missing';
            load();
        });
    }
    async function load(n=1){
        const seq=++generation;
        const valid=()=>seq===generation&&root.isConnected;
        const params=new URLSearchParams(new FormData(form));
        params.set('page',n);
        for(const el of form.querySelectorAll('[data-filters],[data-summary],[data-warnings]'))el.hidden=queue||weekly;
        form.querySelectorAll('[data-tab]').forEach(b=>b.setAttribute('aria-pressed',b.dataset.tab===(weekly?'schedule':queue?'queue':'list')));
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
            const badge=form.querySelector('[data-duty-count]');
            if(badge)badge.textContent=data.team_summary?.duty_pending||0;
            if(weekly&&lead)return schedule(area,data.team_id,lead,badge);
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
                if(weekly)return schedule(area,data.team_id,lead,badge);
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
    form.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{
        queue=b.dataset.tab==='queue';
        weekly=b.dataset.tab==='schedule';
        load();
    });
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
