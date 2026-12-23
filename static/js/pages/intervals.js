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
const metrics={collected_amount:'Cobrado',amount_recovery_rate:'Recuperación (%)',collected_count:'Pagos',count_recovery_rate:'Recup. cant. (%)'};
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

export function editor(root,stages,client,check){
    const countries={ve:'Venezuela · USDT',bo:'Bolivia · BOB'};
    const choices=opts=>Object.entries(opts).map(([key,v])=>`<option value="${key}">${v}</option>`).join('');
    const number=(key,title,value='0')=>`<label>${title}<input data-key="${key}" inputmode="decimal" value="${value}"></label>`;
    const context=`<label>Etapa o tramo<input data-key="bucket" list="active-stages" maxlength="120"></label>
        <label>País del empleado<select data-key="country">${choices(countries)}</select></label>`;
    const button=(action,text)=>`<button type="button" data-edit="${action}">${text}</button>`;
    root.innerHTML=`<datalist id="active-stages"></datalist><div data-blocks></div>${button('add','Agregar regla')}
      <fieldset data-trial><legend>Simulación</legend>${context}${number('amount','Cobrado')}${number('recovery','Recuperación (%)')}
      ${number('count','Pagos')}${number('ratio','Recup. cant. (%)')}</fieldset>`;
    const blocks=root.querySelector('[data-blocks]'),trial=root.querySelector('[data-trial]');
    function catalog(){
        root.querySelector('datalist').replaceChildren(...stages.filter(s=>s.client_id===client.value&&s.is_active&&s.client_active)
            .map(s=>new Option(s.name,s.code)));
    }
    client.addEventListener('change',catalog);
    const field=(el,key)=>el.querySelector(`[data-key="${key}"]`);
    function tier(el,values={}){
        const row=document.createElement('div');
        row.className='interval-row';
        row.innerHTML=`<label>Desde<select data-key="min_op"><option>&gt;=</option><option>&gt;</option></select></label>
            ${number('min','Mínimo','')}<label>Hasta<select data-key="max_op"><option>&lt;</option><option>&lt;=</option></select></label>
            ${number('max','Máximo','')}${number('bonus','Bono')}${number('tl_bonus','Bono TL','')}${button('remove-tier','Quitar')}`;
        el.querySelector('[data-rows]').append(row);
        for(const [k,v] of Object.entries(values))field(row,k).value=v;
        sync(el);
    }
    function sync(el){
        const percent=field(el,'country').value==='bo';
        el.querySelector('[data-percent]').hidden=!percent;
        el.querySelectorAll('[data-key=tl_bonus]').forEach(f=>f.closest('label').hidden=percent);
    }
    function block(e){
        const el=document.createElement('fieldset');
        el.innerHTML=context+`<label>Indicador<select data-key="metric">${choices(metrics)}</select></label>
            <span data-percent>Bono TL: 10% del bono del empleado</span>
            ${button('duplicate','Duplicar')}
            ${button('remove','Quitar regla')}<div data-rows></div>${button('tier','Agregar intervalo')}`;
        blocks.append(el);
        if(e){
            for(const key of ['bucket','country','metric'])if(e[key]!=null)field(el,key).value=e[key];
            e.tiers.forEach(t=>tier(el,t));
        }else tier(el,{min:'0'});
        sync(el);
        return el;
    }
    root.onclick=e=>{
        const b=e.target.closest('[data-edit]');
        if(!b)return;
        const el=b.closest('fieldset');
        switch(b.dataset.edit){
            case 'add':block();break;
            case 'duplicate':{
                const copy=block(read(el));
                el.after(copy);
                field(copy,'bucket').focus();
                field(copy,'bucket').select();
                break;
            }
            case 'remove':el.remove();break;
            case 'tier':tier(el);break;
            case 'remove-tier':b.closest('.interval-row').remove();break;
        }
        check();
    };
    root.oninput=e=>{
        if(e.target.dataset.key==='country'&&blocks.contains(e.target))sync(e.target.closest('fieldset'));
        check();
    };
    function values(el){
        return Object.fromEntries([...el.querySelectorAll('[data-key]')].map(f=>[f.dataset.key,f.value]));
    }
    function read(el){
        return {...values(el),tiers:[...el.querySelectorAll('.interval-row')].map(values)};
    }
    return {
        entries:()=>[...blocks.children].map(read),
        load(text){
            catalog();
            blocks.replaceChildren();
            if(text)deserialize(text).forEach(block);else block();
            field(trial,'bucket').value=field(blocks,'bucket').value;
            field(trial,'country').value=field(blocks,'country').value;
        },
        spec:()=>serialize([...blocks.children].map(read)),
        sample(){
            const v=values(trial);
            return `{"bucket":${quote(v.bucket||field(blocks,'bucket').value)},"country":${quote(v.country)},"collected_amount_micros":${units(v.amount,6)},"recovery_rate_bps":${units(v.recovery,2)},"collected_count":${units(v.count,0)},"count_recovery_rate_bps":${units(v.ratio,2)}}`;
        }
    };
}
