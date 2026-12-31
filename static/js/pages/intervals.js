// Keep integer tokens as decimal strings in the editor, including values above 2^53.
export function units(input,digits) {
    const [whole,part='']=String(input).trim().split('.');
    if(!/^\d+(?:\.\d+)?$/.test(String(input).trim())||part.length>digits)throw Error('Número inválido');
    const n=BigInt(whole+part.padEnd(digits,'0'));
    if(n>9223372036854775807n)throw Error('Número inválido');
    return n.toString();
}
export function decimal(value,digits){
    if(BigInt(value)<0n)return '-'+decimal(-BigInt(value),digits);
    const raw=BigInt(value).toString().padStart(digits+1,'0');
    if(!digits)return raw;
    return (raw.slice(0,-digits)+'.'+raw.slice(-digits)).replace(/0+$/,'').replace(/\.$/,'');
}
const metrics={
    collected_amount:'Monto cobrado', amount_recovery_rate:'Recuperación monto (%)',
    collected_count:'Cantidad de pagos (entero)', count_recovery_rate:'Recuperación cant. (%)'
};
const scale=m=>m==='collected_amount'?6:m==='collected_count'?0:2;
const quote=JSON.stringify;
function signed(input){
    const s=String(input).trim();
    return s.startsWith('-')?String(-BigInt(units(s.slice(1),6))):units(s,6);
}
export const duplicateMessage='No se permiten dos reglas para el mismo cliente, etapa y país del empleado. Cambie el cliente, la etapa o el país del empleado.';
export const fingerprint=(client,e)=>quote([client||'',e.bucket.trim(),e.country]);
export function conflicts(entries,client,owners=new Map(),previous=null,source=new Set()){
    const seen=new Set();
    return entries.some(e=>{
        const key=fingerprint(client,e);
        if(seen.has(key)||source.has(key)||(owners.has(key)&&owners.get(key)!==previous))return true;
        seen.add(key);
        return false;
    });
}
export function serialize(entries){
    if(conflicts(entries,''))throw Error(duplicateMessage);
    const blocks=entries.map(({bucket,country,metric,tiers})=>{
        if(!['ve','bo'].includes(country))throw Error('País del empleado');
        const rows=tiers.map(t=>{
            const bound=key=>t[key]===''?`"${key}":null,"${key}_op":null`:
                `"${key}":${units(t[key],scale(metric))},"${key}_op":${quote(t[key+'_op'])}`;
            const fixed=country==='ve'&&t.tl_bonus!==''&&t.tl_bonus!=null?`,"tl_bonus_micros":${signed(t.tl_bonus)}`:'';
            return `{${bound('min')},${bound('max')},"bonus_micros":${signed(t.bonus)}${fixed}}`;
        });
        const tl=country==='bo'?',"tl_mode":"percent","tl_rate_bps":1000':',"tl_mode":"fixed"';
        return `{"bucket":${quote(bucket.trim())},"country":${quote(country)},"metric":${quote(metric)}${tl},"tiers":[${rows}]}`;
    });
    return `{"mode":"interval","entries":[${blocks}]}`;
}
export function deserialize(text){
    // Quote numeric tokens without touching digits or escaped quotes in labels.
    const spec=JSON.parse(text.replace(/"(?:[^"\\]|\\.)*"|-?\d+/g,v=>v.startsWith('"')?v:quote(v)));
    return spec.entries.map(({tl_rate_bps,...e})=>({...e,...(tl_rate_bps!=null?{tl_rate:decimal(tl_rate_bps,2)}:{}),tiers:e.tiers.map(t=>({
        min:t.min===null?'':decimal(t.min,scale(e.metric)),min_op:t.min_op||'>=',
        max:t.max===null?'':decimal(t.max,scale(e.metric)),max_op:t.max_op||'<',
        bonus:decimal(t.bonus_micros,6),...(t.tl_bonus_micros!=null?{tl_bonus:decimal(t.tl_bonus_micros,6)}:{})
    }))}));
}

export const orderError='Las metas deben ser estrictamente crecientes';
const pasteError='Pegue de 1 a 100 filas de 2 o 3 columnas';
export function stairs(rows,metric){
    let last=-1n;
    return rows.map(({min,bonus,tl_bonus},i)=>{
        const n=BigInt(units(min,scale(metric)));
        if(n<=last)throw Error(orderError);
        last=n;
        return {min,min_op:'>=',max:rows[i+1]?.min??'',max_op:'<',bonus,...(tl_bonus!=null?{tl_bonus}:{})};
    });
}
export function isStaircase(tiers,metric){
    try{
        return stairs(tiers,metric).every((t,i)=>tiers[i].min_op==='>='&&
            tiers[i].max===t.max&&(!t.max||tiers[i].max_op==='<'));
    }catch{return false;}
}
export function parseExcel(text,metric,country){
    const lines=text.split(/\r\n?|\n/).filter(line=>line.trim());
    if(!lines.length||lines.length>100)throw Error(pasteError);
    const rows=lines.map(line=>{
        const cols=line.split('\t').map(v=>v.trim().replace(/%$/,'').trim());
        if(cols.length<2||cols.length>3)throw Error(pasteError);
        const [min,bonus,tl_bonus='']=cols;
        signed(bonus);
        if(tl_bonus) signed(tl_bonus);
        return {min,bonus,...(country==='ve'&&tl_bonus?{tl_bonus}:{})};
    });
    return stairs(rows,metric);
}

export function stageOptions(stages,client){
    const active=stages.filter(s=>s.is_active&&s.client_active&&(!client||s.client_id===client));
    if(!client)return [...new Set(active.map(s=>s.code))].sort().map(code=>[code,code]);
    return active.sort((a,b)=>a.sort_order-b.sort_order||a.code.localeCompare(b.code))
        .map(s=>[s.code,s.name&&s.name!==s.code?s.code+' · '+s.name:s.code]);
}

export function editor(root,stages,client,check){
    const countries={ve:'Venezuela · USDT',bo:'Bolivia · BOB'};
    const choices=opts=>Object.entries(opts).map(([key,v])=>`<option value="${key}">${v}</option>`).join('');
    const input=key=>`<input data-key="${key}" inputmode="decimal" autocomplete="off">`;
    const button=(action,text)=>`<button type="button" data-edit="${action}">${text}</button>`;
    const field=(el,key)=>el.querySelector(`[data-key="${key}"]`);
    const value=(el,key)=>field(el,key).value.trim();
    root.innerHTML=`<p data-empty-stages hidden>Agregue etapas activas en Clientes.</p><div data-blocks></div>
        ${button('add','Agregar regla')}
        <div data-trial><strong>Simulación</strong><select aria-label="Regla"></select>
        <label><span></span>${input('sample')}</label></div>`;
    const blocks=root.querySelector('[data-blocks]'),trial=root.querySelector('[data-trial]');
    const chooser=trial.querySelector('select');
    field(trial,'sample').value='0';
    let available=[];
    function stageOption(name,code){
        const option=new Option(name,code);
        option.setAttribute('translate','no');
        return option;
    }
    function populate(el,selected,history=false){
        const select=field(el,'bucket');
        select.replaceChildren(new Option('— Seleccione etapa —',''));
        for(const [code,name] of available)select.add(stageOption(name,code));
        if(selected&&history&&!available.some(([code])=>code===selected)){
            select.add(stageOption(selected+' '+window.panelText('(Histórico / Inactiva)'),selected));
        }
        select.value=selected;
        if(select.selectedIndex<0)select.selectedIndex=0;
    }
    function catalog(){
        available=stageOptions(stages,client.value);
        root.querySelector('[data-empty-stages]').hidden=available.length>0;
        for(const el of blocks.children)populate(el,value(el,'bucket'));
    }
    function context(el){
        return Object.fromEntries(['bucket','country','metric'].map(k=>[k,value(el,k)]));
    }
    function trialLabel(){
        const el=blocks.children[chooser.selectedIndex];
        trial.hidden=!el;
        if(el)trial.querySelector('span').textContent=metrics[value(el,'metric')];
    }
    function titles(){
        const selected=chooser.selectedIndex;
        chooser.replaceChildren(...[...blocks.children].map(el=>{
            el.querySelector('[data-edit=remove]').disabled=blocks.children.length===1;
            const {bucket,country}=context(el);
            const title=[client.selectedOptions[0]?.text,bucket||'—',window.panelText(countries[country])].join(' · ');
            el.querySelector('strong').textContent=title;
            return stageOption(title,title);
        }));
        chooser.selectedIndex=Math.max(0,Math.min(selected,blocks.children.length-1));
        trialLabel();
    }
    client.addEventListener('change',()=>{catalog();titles();});
    function tier(el,values={}){
        const row=document.createElement('tr');
        row.innerHTML=`<td><div class="bounds"><select aria-label="Desde" data-key="min_op"><option>&gt;=</option><option>&gt;</option></select>
          ${input('min')}<small translate="no"></small>
          <select aria-label="Hasta" data-key="max_op"><option>&lt;</option><option>&lt;=</option></select>${input('max')}</div></td>
          <td>${input('bonus')}</td><td><div>${input('tl_bonus')}<span data-percent>10%</span>
          <button type="button" aria-label="Quitar" data-edit="remove-tier">×</button></div></td>`;
        for(const k of ['min','min_op','max','max_op','bonus','tl_bonus']){
            const f=field(row,k);
            if(['min','max','bonus','tl_bonus'].includes(k))
                f.setAttribute('aria-label',({min:'Meta',max:'Máximo',bonus:'Bonus/Fine',tl_bonus:'TL'})[k]);
            if(values[k]!=null)f.value=values[k];
            else if(k==='bonus')f.value='0';
        }
        el.querySelector('tbody').append(row);
        return row;
    }
    function sync(el){
        el.querySelector('[data-rate-hint]').hidden=!value(el,'metric').endsWith('_recovery_rate');
        const bo=value(el,'country')==='bo', advanced=el.classList.contains('custom');
        const rows=[...el.querySelectorAll('tbody tr')];
        rows.forEach((row,i)=>{
            const min=value(row,'min'),max=rows[i+1]?value(rows[i+1],'min'):'+∞';
            row.querySelector('small').textContent=min&&max?`[${min}, ${max})`:'—';
            field(row,'tl_bonus').hidden=bo;
            row.querySelector('[data-percent]').hidden=!bo;
            for(const key of ['bonus','tl_bonus'])field(row,key).classList.toggle('fine',Number(value(row,key))<0);
            row.querySelector('button').disabled=rows.length===1;
        });
        el.querySelector('[data-edit=tier]').disabled=rows.length>=100;
        el.querySelector('[data-edit=bounds]').textContent=advanced?'Usar metas':'Editar límites';
        el.querySelector('[data-warning]').textContent='';
    }
    function replace(el,tiers,custom){
        el.classList.toggle('custom',custom);
        el.querySelector('tbody').replaceChildren();
        tiers.forEach(t=>tier(el,t));
        sync(el);
    }
    function block(e={bucket:'',country:'ve',metric:'collected_amount',tiers:[{min:'0',max:'',min_op:'>='}]}){
        const el=document.createElement('fieldset');
        el.className='bonus-card';
        el.innerHTML=`<div class="bonus-bar"><strong translate="no"></strong>
            <label>Indicador<select data-key="metric">${choices(metrics)}</select></label>
            ${button('duplicate','Duplicar')}${button('paste','Pegar Excel')}${button('remove','Quitar regla')}</div>
            <p data-rate-hint hidden>Ingrese porcentaje (ej. 40 = 40%)</p>
            <div class="bonus-context"><label>Etapa o tramo<select data-key="bucket" required></select></label>
            <label>País del empleado<select data-key="country">${choices(countries)}</select></label>
            ${button('bounds','Editar límites')}</div>
            <div class="bonus-grid"><table><thead><tr><th>Meta</th><th>Bonus/Fine</th><th>TL</th></tr></thead>
            <tbody data-rows></tbody></table></div>
            ${button('tier','+ Agregar tramo')}<span data-warning aria-live="polite"></span>`;
        blocks.append(el);
        populate(el,e.bucket,true);
        for(const k of ['country','metric'])field(el,k).value=e[k];
        replace(el,e.tiers,!isStaircase(e.tiers,e.metric));
        return el;
    }
    function raw(el){
        return [...el.querySelectorAll('tbody tr')].map(row=>Object.fromEntries(
            [...row.querySelectorAll('[data-key]')].map(f=>[f.dataset.key,f.value.trim()])));
    }
    function read(el){
        const e=context(el),rows=raw(el);
        return {...e,tiers:el.classList.contains('custom')?rows:stairs(rows,e.metric)};
    }
    function applyPaste(el,text){
        const rows=parseExcel(text,value(el,'metric'),value(el,'country'));
        if(!confirm(window.panelText('¿Reemplazar los tramos de este bloque?')))return false;
        replace(el,rows,false);
        chooser.selectedIndex=[...blocks.children].indexOf(el);
        trialLabel();
        check();
        return true;
    }
    function pasteDialog(el){
        const d=document.createElement('dialog');
        d.className='stage-manager';
        d.innerHTML=`<h3>Pegar Excel</h3><p>Meta ⇥ Bonus/Fine ⇥ TL (opcional)</p>
            <textarea rows="7" autofocus translate="no"></textarea><p role="alert"></p>
            <button type="button">Cancelar</button><button type="button" class="selected">Aplicar</button>`;
        el.append(d);
        d.onclose=()=>d.remove();
        d.querySelector('button').onclick=()=>d.close();
        d.querySelector('.selected').onclick=()=>{
            try{if(applyPaste(el,d.querySelector('textarea').value))d.close();}
            catch(err){d.querySelector('p[role]').textContent=err.message;}
        };
        d.showModal();
    }
    blocks.onpaste=e=>{
        if(!e.target.matches('td input'))return;
        const text=e.clipboardData.getData('text/plain');
        if(!text.includes('\t'))return;
        e.preventDefault();
        const el=e.target.closest('.bonus-card');
        try{applyPaste(el,text);}catch(err){el.querySelector('[data-warning]').textContent=err.message;}
    };
    root.onclick=e=>{
        const b=e.target.closest('[data-edit]');
        if(!b)return;
        const el=b.closest('fieldset');
        try{
            switch(b.dataset.edit){
                case 'add':block();break;
                case 'duplicate':{
                    const copy=block(read(el));
                    el.after(copy);
                    field(copy,'bucket').focus();
                    break;
                }
                case 'remove':el.remove();break;
                case 'paste':return pasteDialog(el);
                case 'bounds':{
                    const {tiers,metric}=read(el);
                    const custom=el.classList.contains('custom');
                    if(custom&&!isStaircase(tiers,metric))throw Error('Los límites no forman una escalera continua');
                    replace(el,tiers,!custom);
                    break;
                }
                case 'tier':field(tier(el),'min').focus();sync(el);break;
                case 'remove-tier':b.closest('tr').remove();sync(el);break;
            }
            titles();
            check();
        }catch(err){el.querySelector('[data-warning]').textContent=err.message;}
    };
    root.oninput=e=>{
        if(e.target.closest('dialog'))return;
        const el=e.target.closest('.bonus-card');
        if(el){
            sync(el);
            if(['country','bucket','metric'].includes(e.target.dataset.key))titles();
            chooser.selectedIndex=[...blocks.children].indexOf(el);
        }
        trialLabel();
        check();
    };
    return {
        entries:()=>[...blocks.children].map(context),
        load(text){
            blocks.replaceChildren();
            catalog();
            if(text)deserialize(text).forEach(block);else block();
            chooser.selectedIndex=0;
            titles();
        },
        spec:()=>serialize([...blocks.children].map(read)),
        sample(){
            const {bucket,country,metric}=context(blocks.children[chooser.selectedIndex]);
            const key={collected_amount:'collected_amount_micros',amount_recovery_rate:'recovery_rate_bps',
                collected_count:'collected_count',count_recovery_rate:'count_recovery_rate_bps'}[metric];
            const n=units(value(trial,'sample'),scale(metric));
            return `{"bucket":${quote(bucket)},"country":${quote(country)},${quote(key)}:${n}}`;
        }
    };
}
