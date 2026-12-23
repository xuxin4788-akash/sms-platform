// Keep integer tokens as decimal strings in the editor, including values above 2^53.
export function units(input,digits) {
    const [whole,part='']=String(input).trim().split('.');
    if(!/^\d+(?:\.\d+)?$/.test(String(input).trim())||part.length>digits)throw Error('Número inválido');
    const n=BigInt(whole+part.padEnd(digits,'0'));
    if(n>9223372036854775807n)throw Error('Número inválido');
    return n.toString();
}
export function decimal(value,digits){
    const raw=BigInt(value).toString().padStart(digits+1,'0');
    if(!digits)return raw;
    return (raw.slice(0,-digits)+'.'+raw.slice(-digits)).replace(/0+$/,'').replace(/\.$/,'');
}
const metrics={collected_amount:'Cobrado',amount_recovery_rate:'Recuperación (%)',collected_count:'Pagos',count_recovery_rate:'Recup. cant. (%)'};
const scale=m=>m==='collected_amount'?6:m==='collected_count'?0:2;
const quote=JSON.stringify;
export function serialize(entries){
    const blocks=entries.map(({bucket,country,metric,tiers})=>{
        const rows=tiers.map(t=>{
            const bound=key=>t[key]===''?`"${key}":null,"${key}_op":null`:
                `"${key}":${units(t[key],scale(metric))},"${key}_op":${quote(t[key+'_op'])}`;
            return `{${bound('min')},${bound('max')},"rate_bps":${units(t.rate,2)},"per_case_bonus_micros":${units(t.per,6)},"flat_bonus_micros":${units(t.flat,6)}}`;
        });
        return `{"bucket":${quote(bucket.trim())},"country":${quote(country)},"metric":${quote(metric)},"tiers":[${rows}]}`;
    });
    return `{"mode":"interval","entries":[${blocks}]}`;
}
export function deserialize(text){
    // Quote numeric tokens without touching digits or escaped quotes in labels.
    const spec=JSON.parse(text.replace(/"(?:[^"\\]|\\.)*"|\d+/g,v=>v.startsWith('"')?v:quote(v)));
    return spec.entries.map(e=>({...e,tiers:e.tiers.map(t=>({
        min:t.min===null?'':decimal(t.min,scale(e.metric)),min_op:t.min_op||'>=',
        max:t.max===null?'':decimal(t.max,scale(e.metric)),max_op:t.max_op||'<',
        rate:decimal(t.rate_bps,2),per:decimal(t.per_case_bonus_micros,6),flat:decimal(t.flat_bonus_micros,6)
    }))}));
}

export function editor(root,stages,client,check){
    const countries={all:'Todos',ve:'Venezuela',bo:'Bolivia'};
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
            ${number('max','Máximo','')}${number('rate','Comisión (%)')}${number('per','Bono por pago')}${number('flat','Bono fijo')}${button('remove-tier','Quitar')}`;
        el.querySelector('[data-rows]').append(row);
        for(const [k,v] of Object.entries(values))field(row,k).value=v;
    }
    function block(e){
        const el=document.createElement('fieldset');
        el.innerHTML=context+`<label>Indicador<select data-key="metric">${choices(metrics)}</select></label>
            ${button('remove','Quitar regla')}<div data-rows></div>${button('tier','Agregar intervalo')}`;
        blocks.append(el);
        if(e){
            for(const key of ['bucket','country','metric'])field(el,key).value=e[key];
            e.tiers.forEach(t=>tier(el,t));
        }else tier(el,{min:'0'});
    }
    root.onclick=e=>{
        const b=e.target.closest('[data-edit]');
        if(!b)return;
        const el=b.closest('fieldset');
        switch(b.dataset.edit){
            case 'add':block();break;
            case 'remove':el.remove();break;
            case 'tier':tier(el);break;
            case 'remove-tier':b.closest('.interval-row').remove();break;
        }
        check();
    };
    root.oninput=check;
    function values(el){
        return Object.fromEntries([...el.querySelectorAll('[data-key]')].map(f=>[f.dataset.key,f.value]));
    }
    return {
        load(text){
            catalog();
            blocks.replaceChildren();
            if(text)deserialize(text).forEach(block);else block();
            field(trial,'bucket').value=field(blocks,'bucket').value;
            field(trial,'country').value=field(blocks,'country').value;
        },
        spec:()=>serialize([...blocks.children].map(el=>({...values(el),tiers:[...el.querySelectorAll('.interval-row')].map(values)}))),
        sample(){
            const v=values(trial);
            return `{"bucket":${quote(v.bucket||field(blocks,'bucket').value)},"country":${quote(v.country)},"collected_amount_micros":${units(v.amount,6)},"recovery_rate_bps":${units(v.recovery,2)},"collected_count":${units(v.count,0)},"count_recovery_rate_bps":${units(v.ratio,2)}}`;
        }
    };
}
