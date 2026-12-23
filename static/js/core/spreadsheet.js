import {api} from './api.js';
import {state,language} from './state.js';

const t = text => language()==='zh' ? (window.panelLabels[text]||text) : text;

export async function downloadSheet(url,name) {
    const res=await fetch(url,{cache:'no-store',headers:{'X-Work-User':String(state.user.id)}});
    if(!res.ok || !res.headers.get('Content-Type')?.includes('spreadsheetml')) {
        throw Error(t('No se pudo descargar el archivo.'));
    }
    const a=document.createElement('a');
    a.href=URL.createObjectURL(await res.blob());
    a.download=name;
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
}

export function importDialog(root,{title,fields,template,url,summary,refresh,notice}) {
    const dialog=document.createElement('dialog');
    dialog.className='hire sheet-import';
    dialog.innerHTML=`<h2>${title}</h2>
        <form>${fields}
        <label>Excel (.xlsx, 2 MB)<input name="file" type="file" required accept=".xlsx"></label>
        <button class="primary" type="submit">Importar</button></form>
        <p data-busy hidden>Importando… Espere a que termine la operación.</p>
        <div role="alert"></div><section role="status"></section>
        <button type="button" data-close>Cerrar</button>`;
    root.append(dialog);
    const form=dialog.querySelector('form'), error=dialog.querySelector('[role=alert]');
    const close=dialog.querySelector('[data-close]'), busy=dialog.querySelector('[data-busy]');
    close.onclick=()=>dialog.close();
    dialog.onclose=()=>dialog.remove();
    dialog.oncancel=e=>{if(form.inert)e.preventDefault();};
    if(template)form.querySelector('[data-template]').onclick=async e=>{
        const button=e.currentTarget;
        button.disabled=true;
        error.textContent='';
        try{await template();}
        catch(err){error.textContent=err.message;}
        finally{button.disabled=false;}
    };
    form.onsubmit=async e=>{
        e.preventDefault();
        if(form.inert||form.hidden)return;
        error.replaceChildren();
        close.disabled=form.inert=true;
        busy.hidden=false;
        try{
            const result=await api(url,{method:'POST',body:new FormData(form)});
            form.hidden=true;
            dialog.querySelector('[role=status]').textContent=summary(result);
            notice?.(error,result);
            await refresh();
        }catch(err){
            error.textContent=err.message;
            for(const item of err.rows||[]){
                const line=document.createElement('p');
                line.textContent=[t('Fila')+' '+item.row,item.username,item.field,item.error].filter(Boolean).join(' · ');
                error.append(line);
            }
        }finally{
            busy.hidden=true;
            close.disabled=form.inert=false;
        }
    };
    dialog.showModal();
}
