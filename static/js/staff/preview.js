import { state } from '../core/state.js';

const titles={back:'Reverso de cédula',identity:'Cedula de Identidad',resume:'CV',portrait:'Foto del empleado',front:'Frente de cédula',compare:'Comparar identidad'};

export function showPdf(target,url){
    target.innerHTML=`<p class="hire-actions"><a class="download" target="_blank" rel="noopener noreferrer">Abrir en otra pestaña</a>
        <a class="download" download="resume.pdf">Descargar</a></p><iframe title="CV"></iframe>`;
    target.querySelectorAll('a').forEach(a=>a.href=url);
    target.querySelector('iframe').src=url;
}

export function preview(dialog,person){
    const viewer=state.user, panel=dialog.querySelector('[data-docs]');
    const fields=person.preview_fields;
    const keys=['resume','portrait','front','back'].filter(k=>fields.includes(k));
    if(fields.includes('identity')) keys.push('compare');
    if(fields.includes('identity') && (fields.includes('back') || viewer.role==='team_admin'))keys.push('identity');
    panel.innerHTML='<div class="hire-actions">'+keys.map(k=>`<button data-preview="${k}">${titles[k]}</button>`).join('')+
        '</div><div data-media><p>Selecciona un documento para verlo.</p></div>';
    const target=panel.querySelector('[data-media]');
    const urls=new Set();
    let controller;
    function clear(){
        controller?.abort();
        for(const url of urls) URL.revokeObjectURL(url);
        urls.clear();
        target.replaceChildren();
    }
    const observer=new MutationObserver(()=>{
        if(!dialog.isConnected) dispose();
    });
    function dispose(){
        observer.disconnect();
        window.removeEventListener('pagehide',dispose);
        clear();
    }
    observer.observe(document.body,{subtree:true,childList:true});
    dialog.addEventListener('close',dispose,{once:true});
    window.addEventListener('pagehide',dispose,{once:true});
    async function load(key,signal){
        const original='/api/staff/'+person.id+'/attachments/'+key;
        const response=await fetch(original+(key==='identity'?'':'?variant=thumb'),{
            headers:{'X-Work-User':String(viewer.id)},signal,cache:'no-store'});
        if(!response.ok) throw new Error();
        if(key==='identity') return (await response.json()).value;
        const blob=await response.blob();
        if(signal.aborted||viewer!==state.user||!dialog.open||!['image/jpeg','application/pdf'].includes(blob.type)) throw new Error();
        const url=URL.createObjectURL(blob);
        urls.add(url);
        return {blob,url,original,pdf:blob.type==='application/pdf'};
    }
    panel.querySelectorAll('[data-preview]').forEach(b=>b.onclick=async()=>{
        clear();
        controller=new AbortController();
        const signal=controller.signal,key=b.dataset.preview;
        panel.querySelectorAll('[data-preview]').forEach(tab=>tab.setAttribute('aria-pressed',tab===b));
        target.textContent='Cargando documento…';
        try {
            if(key==='compare'){
                const [front,portrait,id]=await Promise.allSettled(['front','portrait','identity'].map(k=>
                    fields.includes(k)?load(k,signal):null));
                if(signal.aborted||!dialog.open||viewer!==state.user) return;
                target.innerHTML='<p>Cedula de Identidad</p><strong translate="no"></strong><div class="compare"><img alt="Frente de cédula"><img alt="Foto del empleado"></div>';
                const missing=window.panelText?.('No disponible')||'No disponible';
                target.querySelector('strong').textContent=id.value||missing;
                target.querySelectorAll('img').forEach((img,i)=>{
                    const file=[front,portrait][i].value;
                    if(file){
                        img.src=file.url;
                        zoomable(img,file.blob,img.alt,file.original);
                    }
                    else {
                        const slot=document.createElement('span');
                        slot.textContent=img.alt+' · '+missing;
                        img.replaceWith(slot);
                    }
                });
                return;
            }
            if(key==='identity'){
                const value=await load(key,signal);
                if(!signal.aborted&&dialog.open&&viewer===state.user)target.textContent=value;
                return;
            }
            const {url,pdf,blob,original}=await load(key,signal);
            if(signal.aborted) return;
            if(!pdf){
                showImage(target,url);
                return zoomable(target.querySelector('img'),blob,titles[key],original);
            }
            showPdf(target,url);
        } catch {
            if(signal.aborted) return;
            clear();
            target.textContent='Documento no disponible.';
        }
    });
    const initial=panel.querySelector('[data-preview=compare]')||panel.querySelector('[data-preview=portrait]');
    initial?.click();
}

function showImage(target,url){
    target.innerHTML=`<div class="hire-actions"><button data-scale="100">Ajustar</button>
        <button data-scale="150">150%</button><button data-scale="200">200%</button>
        <button data-turn="-90">↶ 90°</button><button data-turn="90">↷ 90°</button></div>
        <div class="viewer"><div><img alt=""></div></div>`;
    const img=target.querySelector('img'), frame=img.parentElement;
    let angle=0,scale=100;
    function resize(){
        if(!img.naturalWidth) return;
        const side=angle%180!==0;
        const w=frame.parentElement.clientWidth*scale/100;
        const h=w*(side?img.naturalWidth/img.naturalHeight:img.naturalHeight/img.naturalWidth);
        frame.style.cssText=`position:relative;width:${w}px;height:${h}px`;
        img.style.cssText=`position:absolute;top:50%;left:50%;width:${side?h:w}px;transform:translate(-50%,-50%) rotate(${angle}deg)`;
    }
    img.onload=resize;
    img.src=url;
    target.querySelector('.hire-actions').onclick=e=>{
        if(e.target.dataset.turn) angle+=Number(e.target.dataset.turn);
        if(e.target.dataset.scale) scale=Number(e.target.dataset.scale);
        resize();
    };
}

export function zoomable(img,blob,title,original){
    img.tabIndex=0;
    img.setAttribute('role','button');
    img.alt=window.panelText?.(title)||title;
    img.title=window.panelText?.('Clic para ampliar')||'Clic para ampliar';
    img.onclick=()=>openPhotoLightbox(img,blob,title,{isBlob:true,original});
    img.onkeydown=e=>{
        if(e.key==='Enter'||e.key===' '){
            e.preventDefault();
            img.click();
        }
    };
}

export function openPhotoLightbox(host,blobOrUrl,title,{isBlob=blobOrUrl instanceof Blob,original}={}){
    const dialog=document.createElement('dialog');
    dialog.className='hire photo-lightbox';
    dialog.innerHTML='<header class="hire-row"><strong></strong><button type="button">Cerrar</button></header><section></section>';
    dialog.querySelector('strong').textContent=window.panelText?.(title)||title;
    const url=isBlob?URL.createObjectURL(blobOrUrl):blobOrUrl;
    const owner=host.closest('dialog'),viewer=state.user,controller=new AbortController();
    let full;
    const observer=new MutationObserver(()=>{
        if(!host.isConnected||!dialog.isConnected||!dialog.open)close();
    });
    function close(){
        if(controller.signal.aborted)return;
        controller.abort();
        if(full)URL.revokeObjectURL(full);
        observer.disconnect();
        window.removeEventListener('pagehide',close);
        owner?.removeEventListener('close',close);
        if(dialog.open)dialog.close();
        dialog.remove();
        if(isBlob)URL.revokeObjectURL(url);
    }
    dialog.onclose=close;
    dialog.querySelector('button').onclick=close;
    dialog.oncancel=e=>{e.preventDefault();close();};
    dialog.onclick=e=>{
        if(e.target!==dialog)return;
        const r=dialog.getBoundingClientRect();
        if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)close();
    };
    window.addEventListener('pagehide',close);
    owner?.addEventListener('close',close);
    document.body.append(dialog);
    dialog.showModal();
    observer.observe(document.body,{subtree:true,childList:true,attributes:true,attributeFilter:['open']});
    showImage(dialog.querySelector('section'),url);
    const img=dialog.querySelector('img');
    img.alt=dialog.querySelector('strong').textContent;
    async function upgrade(){
        const {signal}=controller;
        const valid=()=>!signal.aborted&&dialog.open&&host.isConnected&&viewer===state.user;
        try{
            const res=await fetch(original,{signal,cache:'no-store',headers:{'X-Work-User':String(viewer.id)}});
            if(!res.ok||!valid())return;
            const blob=await res.blob();
            if(blob.type!=='image/jpeg'||!valid())return;
            const ready=new Image();
            ready.src=full=URL.createObjectURL(blob);
            await ready.decode();
            if(valid())img.src=full;
        }catch{
            if(full&&!signal.aborted)URL.revokeObjectURL(full);
            full=null;
        }
    }
    if(original)upgrade();
}
