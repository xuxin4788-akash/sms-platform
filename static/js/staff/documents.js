import { cleanIdentity } from './application.js';
import { api } from '../core/api.js';
import { state } from '../core/state.js';
import { smsText } from '../core/i18n.js';

export async function openStaffDocuments(parent, profile, viewer) {
    const t = smsText;
    const labels = {identity:t('Número de identificación','身份证号'),portrait:t('Foto del empleado','员工照片'),
        front:t('Identificación · frente','身份证正面'),back:t('Identificación · reverso','身份证反面')};
    const panel = document.createElement('dialog');
    panel.style.cssText='width:min(580px,94vw);max-height:88vh;overflow:auto;border:1px solid #dce3ee;border-radius:14px;margin:auto;padding:20px;color:inherit';
    parent.append(panel);
    let blobURL;
    function clearImage() {
        if (blobURL) URL.revokeObjectURL(blobURL);
        blobURL = null;
        preview.replaceChildren();
    }
    function dispose(){
        clearImage();
        observer.disconnect();
        window.removeEventListener('pagehide',dispose);
        panel.remove();
    }
    const observer=new MutationObserver(()=>{if(!panel.isConnected)dispose();});
    observer.observe(document.body,{subtree:true,childList:true});
    panel.onclose=dispose;
    window.addEventListener('pagehide',dispose);
    panel.innerHTML=`<div class="flex-between"><h3></h3><button class="btn btn-secondary btn-sm">${t('Cerrar','关闭')}</button></div>
        <p class="text-secondary"></p>
        <p role="status"></p><form autocomplete="off"></form><div data-preview></div>`;
    const get = selector => panel.querySelector(selector);
    get('h3').textContent=profile.number+' · '+profile.full_name;
    get('p').textContent=t('Cuentas vinculadas','已绑定账户')+' · '+(profile.bindings.map(b=>b.username).join(', ')||'—');
    get('button').onclick=()=>panel.close();
    panel.showModal();
    const form=get('form'), status=get('[role=status]'), preview=get('[data-preview]');
    const valid=()=>panel.open && panel.isConnected && state.user===viewer;
    const call = (action,body=new FormData())=>{
        body.set('action',action);
        return api('/api/staff/'+profile.id+'/documents',{method:'POST',body,headers:{'X-Work-User':String(viewer.id)}});
    };
    async function run(fn) {
        if (!valid() || form.inert) return;
        form.inert=true;
        clearImage();
        status.textContent=t('Procesando…','处理中…');
        try {
            await fn();
        } catch(e) {status.textContent=e.message;}
        finally {form.inert=false;}
    }
    async function load(message) {
        const info=await call('summary');
        if (!valid()) return;
        status.textContent=message;
        const edit=document.createElement('details');
        edit.open=!info.fields.includes('identity');
        const heading=document.createElement('summary');
        heading.textContent=t('Modificar / registrar documento ID','修改或补录身份证号');
        edit.append(heading);
        if(!info.managed_photos&&viewer.role==='admin')edit.insertAdjacentHTML('beforeend',`<p>${t('JPG, PNG o WebP · 4 MB y 16 MP por foto. Los campos vacíos conservan los datos guardados.',
        '支持 JPG、PNG、WebP，每张限 4 MB 和 1600 万像素。留空保留原资料。')}</p>`);
        form.replaceChildren(edit);
        for (const [key,title] of Object.entries(labels)) {
            if(info.managed_photos&&key!=='identity')continue;
            const saved=info.fields.includes(key);
            const summary=document.createElement('p');
            summary.textContent=title+' · '+(saved?(key==='identity'?info.masked:t('Guardado','已保存')):t('Pendiente','待补充'));
            form.insertBefore(summary,edit);
            const line=document.createElement('div');
            line.style.marginBottom='12px';
            line.innerHTML=`<label style="display:block">${title} · <small></small>
                <input class="form-control" name="${key}" ${key==='identity'?'type="text" maxlength="64" autocomplete="off" spellcheck="false"':'type="file" accept="image/jpeg,image/png,image/webp"'}></label>`;
            if (viewer.role==='team_admin' && key!=='identity') {
                if (!saved) continue;
                line.querySelector('input').remove();
            }
            if(key==='identity') line.insertAdjacentHTML('beforeend','<small>Use 4 a 48 letras o dígitos. Se eliminan espacios, puntos, comas y guiones.</small>');
            line.querySelector('small').textContent=saved?(key==='identity'?info.masked:t('Guardado','已保存')):t('Pendiente','待补充');
            if (saved) {
                const view=document.createElement('button');
                view.type='button';
                view.className='btn btn-secondary btn-sm';
                view.textContent=t('Ver','查看');
                view.onclick=()=>run(async()=>{
                    const body=new FormData();
                    body.set('field',key);
                    const result=key==='identity' ? await call('view',body) :
                        await fetch('/api/staff/'+profile.id+'/attachments/'+key,{headers:{'X-Work-User':String(viewer.id)}});
                    if (key!=='identity' && !result.ok) throw new Error(t('No disponible','暂不可用'));
                    const blob=key==='identity'?null:await result.blob();
                    if (!valid()) return;
                    status.textContent='';
                    const hide=document.createElement('button');
                    hide.type='button';
                    hide.className='btn btn-secondary btn-sm';
                    hide.textContent=t('Ocultar','隐藏');
                    hide.onclick=clearImage;
                    preview.append(hide);
                    const item=document.createElement(key==='identity'?'p':'img');
                    if (key==='identity') item.textContent=result.value;
                    else {blobURL=URL.createObjectURL(blob); item.src=blobURL; item.alt=title; item.style.cssText='display:block;max-width:100%';}
                    preview.append(item);
                    preview.scrollIntoView({block:'nearest'});
                });
                if(key==='identity')view.textContent=t('Ver número','查看证件号');
                summary.append(' ', view);
            }
            if(line.querySelector('input'))edit.append(line);
        }
        edit.insertAdjacentHTML('beforeend',`<button type="submit" class="btn btn-primary btn-sm">${t('Guardar documentos','保存证件资料')}</button>`);
        form.onsubmit=e=>{
            e.preventDefault();
            const body=new FormData();
            for (const input of form.querySelectorAll('input')) {
                if (input.type==='file' && input.files.length) body.set(input.name,input.files[0]);
                if (input.name==='identity' && input.value) {
                    const identity=cleanIdentity(input.value);
                    if (!identity) {
                        status.textContent=t('Documento inválido: use 4 a 48 letras o dígitos','身份证号需为 4-48 位字母或数字');
                        return;
                    }
                    body.set(input.name,identity);
                }
            }
            if (!Array.from(body.keys()).length) {status.textContent=t('Sin cambios','未填写新资料');return;}
            body.set('version',info.version);
            body.set('revision',info.revision);
            run(async()=>{
                await call('save',body);
                if (valid()) await load(t('Guardado','已保存'));
            });
        };
    }
    await run(()=>load(''));
}
