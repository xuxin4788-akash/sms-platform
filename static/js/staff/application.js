import {captureSlot,mountCapture} from './capture.js';
export const questions = {
    avail_9_to_6:'¿Cuenta con disponibilidad horaria de 9:00am a 6:00pm?',
    has_stable_internet:'¿Posee conexión de Internet estable?',
    has_android:'¿Posee dispositivo Android?',
    has_computer:'¿Tienes ordenador o laptop?'
};
export const names = {
    email:'Dirección de correo electrónico',first_names:'Nombres Completos',last_names:'Apellidos Completos',
    age:'Edad',identity:'Cedula de Identidad',contact_phone:'Telefono',residence_state:'Estado de Residencia',
    ...questions,power_backup:'¿Cuentas con métodos de respaldo eléctrico?',power_backup_other:'Otro'
};
const states = 'Amazonas|Anzoátegui|Apure|Aragua|Barinas|Bolívar|Carabobo|Cojedes|Delta Amacuro|Falcón|Guárico|Lara|La Guaira|Mérida|Miranda|Monagas|Nueva Esparta|Portuguesa|Sucre|Táchira|Trujillo|Yaracuy|Zulia|Distrito Capital'.split('|');
export const regions=country=>country==='bo'?'Beni|Chuquisaca|Cochabamba|La Paz|Oruro|Pando|Potosí|Santa Cruz|Tarija'.split('|'):states;
export const countryField='<label>País<select required name="country"><option value="ve">Venezuela</option><option value="bo">Bolivia</option></select></label>';
export const power = ['Mini UPS','Powerbank','Estación de Energía','Planta Eléctrica','Ninguno'];
const images = 'image/jpeg,image/png,image/webp';

export function cleanIdentity(value){
    const cleaned=value.normalize('NFKC').replace(/[\s.,-]/gu,'');
    return [...value].length<=64 && /^[A-Za-z0-9]{4,48}$/.test(cleaned)?cleaned:null;
}

export function applicationForm(form,send) {
    const input = (name,attrs='')=>`<label><span>${names[name]}</span><input required name="${name}" ${attrs}></label>`;
    form.innerHTML = `<section><h2>01 · Datos personales</h2><div class="hire-grid">
        ${form.dataset.country?`<p>${form.dataset.country==='bo'?'Bolivia':'Venezuela'}</p>`:countryField}
        ${input('email','type="email" maxlength="254" pattern=".+@.+[.].+"')}
        ${input('first_names','maxlength="100"')}${input('last_names','maxlength="100"')}
        ${input('age','type="number" min="18" max="80"')}
        <div>${input('identity','autocomplete="off" maxlength="64"')}
        <small>Use 4 a 48 letras o dígitos. Se eliminan espacios, puntos, comas y guiones.</small></div>
        ${input('contact_phone','type="tel" maxlength="64"')}
        <label><span>Estado de Residencia</span><select name="residence_state" required>
        <option value="">Selecciona un estado</option>${regions(form.dataset.country).map(s=>`<option translate="no" value="${s}">${s}</option>`).join('')}</select></label>
        </div></section>
        <section><h2>02 · Horario y equipos</h2>
        ${Object.entries(questions).map(([key,q])=>`<fieldset><legend>${q}</legend>
        <label><input type="radio" name="${key}" value="1" required> Sí</label>
        <label><input type="radio" name="${key}" value="0"> No</label></fieldset>`).join('')}
        <fieldset><legend>${names.power_backup}</legend><small>Seleccione una o más opciones.</small>
        <div>${power.map(v=>`<label><input type="checkbox" name="power_backup" value="${v}"> ${v}</label>`).join('')}
        <label><input type="checkbox" data-other> Otro</label></div>
        <input name="power_backup_other" maxlength="120" placeholder="Especifica el respaldo" disabled hidden></fieldset></section>
        <section><h2>03 · Documentos</h2><p>Envía tus documentos solo por este formulario HTTPS. Se transmiten cifrados. No compartas el enlace.</p>
        ${captureSlot('front','Foto de Cédula de Identidad')}
        ${captureSlot('portrait','Foto del empleado')}
        <label class="hire-file"><strong>CV / Hoja de Vida</strong>
        <small>PDF, JPG, PNG o WebP · 2 MB</small>
        <input type="file" required name="resume" accept="${images},application/pdf"></label>
        <p role="alert"></p><button type="submit" class="primary">Enviar postulación</button></section>`;
    if(form.elements.country) form.elements.country.onchange=e=>{
        form.elements.residence_state.length=1;
        for(const name of regions(e.target.value)) form.elements.residence_state.add(new Option(name,name));
    };
    const photo=mountCapture(form);
    const error=form.querySelector('[role=alert]'), button=form.querySelector('[type=submit]');
    const other=form.querySelector('[data-other]'), text=form.elements.power_backup_other;
    const boxes=[...form.querySelectorAll('[type=checkbox]')];
    form.onchange=({target})=>{
        if(!boxes.includes(target)) return;
        if(target.checked) for(const box of boxes) {
            if(box!==target && (box.value==='Ninguno'||target.value==='Ninguno')) box.checked=false;
        }
        text.required=other.checked;
        text.hidden=text.disabled=!other.checked;
        if(!other.checked) text.value='';
    };
    form.onsubmit=async event=>{
        event.preventDefault();
        if(button.disabled) return;
        error.textContent='';
        if(!boxes.some(b=>b.checked)||(other.checked&&!text.value.trim())){
            error.textContent='Indica el respaldo eléctrico o selecciona Ninguno.'; return;
        }
        const ve=(form.dataset.country||form.elements.country.value)==='ve';
        const raw=form.elements.contact_phone.value;
        const phone=(ve?raw.normalize('NFKC'):raw).replace(/[ ().-]/g,'');
        if(ve&&!/^\+?(?:00)?(?:58)?0?4(?:12|14|16|22|24|26)(?!(\d)\1{6}$)\d{7}$/.test(phone)){
            error.textContent='Celular VE no válido. Use 412, 414, 416, 422, 424 o 426 y siete dígitos no todos iguales.';
            return;
        }
        const identity=cleanIdentity(form.elements.identity.value);
        if(!/^\+?[0-9]{7,15}$/.test(phone)||!identity){
            error.textContent='Revisa el teléfono y la cédula.'; return;
        }
        const file=form.elements.resume.files[0];
        if(!file?.size || file.size>2*1024*1024 ||
            !(images.split(',').includes(file.type)||file.type==='application/pdf')){
            error.textContent='Revisa el formato y el tamaño de los archivos.'; return;
        }
        button.disabled=true;
        try {
            const body=new FormData(form);
            body.set('identity',identity);
            for(const field of ['front','portrait']){
                const ticket=photo(field);
                if(!ticket){
                    error.textContent=window.panelText?.('Toma ambas fotos antes de enviar.')||'Toma ambas fotos antes de enviar.';
                    button.disabled=false;
                    return;
                }
                body.set(field+'_capture_id',ticket.capture_id);
                body.set(field+'_viewer_token',ticket.viewer_token);
            }
            await send(body);
            form.reset();
            form.replaceChildren();
            form.hidden=true;
        } catch {
            error.textContent='No es posible procesar esta solicitud.';
            button.disabled=false;
        }
    };
}

const form=document.querySelector('.apply-body #application');
if(form) applicationForm(form,async body=>{
    const response=await fetch('/api/staff'+location.pathname,{method:'POST',body,credentials:'omit',referrerPolicy:'no-referrer'});
    if(response.status!==201) throw new Error();
    document.querySelector('.apply [role=status]').textContent='Postulación recibida. Gracias por tu interés.';
});
