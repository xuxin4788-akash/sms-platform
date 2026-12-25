// The rule editor keeps aliases and advanced settings. Uploads resolve one header per field.
export const groups={
    common:{external_case_id:'ID del caso *',raw_agent_ref:'Número o cuenta del gestor',currency:'Moneda'},
    assignment:{total_due:'Total adeudado',principal:'Capital',assigned_date:'Fecha de asignación',
        bucket:'Tramo del caso',dpd:'Días de mora',due_date:'Fecha de vencimiento'},
    optional:{debtor_name:'Nombre del deudor',phone:'Teléfono',identity:'Documento de identidad'},
    repayment:{paid_amount:'Importe pagado *',paid_at:'Fecha y hora del pago',paid_date_ve:'Día del pago (VE)',external_tx_id:'ID de transacción'}
};
const titles={common:'Campos comunes',assignment:'Asignaciones',optional:'Datos opcionales del deudor',repayment:'Pagos'};
const scopes=kind=>Object.keys(groups).filter(g=>!kind||g==='common'||g===kind||(kind==='assignment'&&g==='optional'));
const fields=kind=>scopes(kind).flatMap(g=>Object.keys(groups[g]));
const normalize=s=>s.toLowerCase().normalize('NFKD').replace(/[^a-z0-9\u4e00-\u9fff]/g,'');
export const aliases=value=>Array.isArray(value)?value:value?[value]:[];
export const parseAliases=text=>[...new Set(text.split(/[,，]/).map(v=>v.trim()).filter(Boolean))];

export function conflict(columns,kind){
    if(!kind)return conflict(columns,'assignment')||conflict(columns,'repayment');
    const seen=new Map();
    for(const field of fields(kind)){
        for(const alias of aliases(columns[field])){
            const key=normalize(alias);
            if(seen.has(key)&&seen.get(key)!==field)return true;
            seen.set(key,field);
        }
    }
    return false;
}

export function resolveColumns(spec,kind,{headers,suggested}){
    const selected={}, used=new Set();
    const byName=new Map(headers.map(v=>[normalize(v),v]));
    for(const key of fields(kind)){
        const names=aliases(spec.columns?.[key]);
        if(!names.length)continue;
        selected[key]=names.map(n=>byName.get(normalize(n))).find(Boolean)||'';
        used.add(selected[key]);
    }
    for(const key of fields(kind)){
        if(!(key in selected)&&suggested[key]&&!used.has(suggested[key]))selected[key]=suggested[key];
    }
    return selected;
}

export function serialize(spec,columns,kind){
    const result={...spec,columns:{}};
    for(const key of fields(kind)){
        if(aliases(columns[key]).length)result.columns[key]=columns[key];
    }
    return result;
}

const composite=['external_case_id','paid_date_ve','paid_amount_micros'];
const clash='Dos campos usan la misma columna.';
const duplicate='Hay encabezados duplicados. Corrija el archivo.';
const missing='Revise los campos obligatorios y la fecha del pago.';

export function mappingEditor(root,{kind='',spec={},probe,change,file}){
    const $=q=>root.querySelector(q);
    const upload=!!kind;
    const original=spec.columns||{};
    let columns={...original}, dirty=false, generation=0, problem='', pending=false, detected=false;
    root.innerHTML=`<legend>Mapa de columnas</legend>
        ${upload?'':'<label>Archivo de muestra<input type="file" accept=".csv,.xlsx" data-sample></label>'}
        <label>Hoja<select data-opt="sheet_name"></select></label>
        <label>Fila de encabezados<input data-opt="header_row" type="number" min="1" max="50000" placeholder="Automático"></label>
        <label>Separador decimal<select data-opt="decimal_sep"><option value="">Automático</option><option>.</option><option>,</option></select></label>
        <label>Moneda predeterminada<input data-opt="default_currency" maxlength="3" pattern="[A-Za-z]{3}" placeholder="USD"></label>
        <label><input type="checkbox" data-opt="skip_summary_rows">Omitir totales</label>
        <label><input type="checkbox" data-opt="match_extension">Permitir coincidencia por extensión</label>
        ${kind==='assignment'?'':'<label>Deduplicación de pagos<select data-opt="dedup"><option value="">Automático</option><option value="combo">Combinación de caso, día e importe</option><option value="tx">Exigir ID de transacción</option></select></label>'}
        <p data-map-status role="status"></p><div data-columns></div>
        ${upload?'':'<details><summary>JSON avanzado</summary><pre translate="no"></pre></details>'}`;
    const opt=key=>$('[data-opt="'+key+'"]');
    const sheet=opt('sheet_name'), row=opt('header_row'), status=$('[data-map-status]');
    const edits={...spec};
    const authored={...original};
    const initial={skip_summary_rows:true,...spec,dedup:spec.repayment_dedup_fields?.length===1?'tx':spec.repayment_dedup_fields?'combo':''};
    sheet.add(new Option('Automático',''));
    if(spec.sheet_name)sheet.add(new Option(spec.sheet_name,spec.sheet_name));
    for(const el of root.querySelectorAll('[data-opt]')){
        const value=initial[el.dataset.opt];
        if(el.type==='checkbox')el.checked=!!value;
        else el.value=value??'';
    }
    const value=()=>serialize(edits,columns,kind);
    function validate(){
        const invalid=upload&&(!detected||!columns.external_case_id||kind==='repayment'&&
            (!columns.paid_amount||!(columns.paid_at||columns.paid_date_ve)||opt('dedup').value==='tx'&&!columns.external_tx_id));
        const error=problem||(conflict(columns,kind)?clash:invalid?missing:'');
        status.textContent=pending?'Leyendo encabezados…':error;
        if(!upload)$('pre').textContent=JSON.stringify(value(),null,2);
        return error;
    }
    function addHeader(select,h){
        const option=new Option(h,h);
        option.setAttribute('translate','no');
        select.append(option);
    }
    function draw(headers=[]){
        const holder=$('[data-columns]');
        holder.replaceChildren();
        if(!upload){
            const list=document.createElement('datalist');
            list.id='map-headers';
            for(const h of headers)addHeader(list,h);
            holder.append(list);
        }
        for(const group of scopes(kind)){
            const optional=group==='optional';
            const section=document.createElement(optional?'details':'section');
            section.innerHTML=optional?'<summary></summary>':'<strong></strong>';
            section.firstChild.textContent=titles[group];
            if(group==='repayment')section.insertAdjacentHTML('beforeend','<small>Elija la hora o el día del pago.</small>');
            for(const [key,title] of Object.entries(groups[group])){
                const label=document.createElement('label');
                label.textContent=title;
                const input=document.createElement(upload?'select':'input');
                input.dataset.column=key;
                if(upload){
                    input.add(new Option('—',''));
                    for(const h of headers)addHeader(input,h);
                    input.value=columns[key]||'';
                }else{
                    input.setAttribute('list','map-headers');
                    input.placeholder='Alias separados por comas';
                    input.value=aliases(columns[key]).join(', ');
                }
                label.append(input);
                section.append(label);
            }
            holder.append(section);
        }
    }
    async function read(){
        const seq=++generation;
        const sample=upload?file:$('[data-sample]').files[0];
        if(!sample){
            pending=false;
            problem='';
            $('[data-columns]').inert=false;
            validate();
            change();
            return;
        }
        const data=new FormData();
        data.set('file',sample);
        if(kind)data.set('kind',kind);
        if(sheet.value)data.set('sheet_name',sheet.value);
        if(row.value)data.set('header_row',row.value);
        pending=true;
        $('[data-columns]').inert=true;
        problem='';
        validate();
        change();
        try{
            const info=await probe(data);
            if(seq!==generation||!root.isConnected)return;
            detected=true;
            const selected=sheet.value;
            sheet.replaceChildren(new Option('Automático',''));
            for(const h of info.sheets)addHeader(sheet,h);
            sheet.value=selected;
            sheet.disabled=!info.sheets.length;
            row.placeholder=String(info.header_row);
            problem=info.duplicate_headers.length?window.panelText(duplicate)+' '+info.duplicate_headers.join(' · '):'';
            const matches=resolveColumns({columns:authored},kind,info);
            columns=upload?matches:{...matches,...authored};
            draw(info.headers);
        }catch(err){
            if(seq!==generation)return;
            problem=err.message;
        }finally{
            if(seq===generation&&root.isConnected){
                pending=false;
                $('[data-columns]').inert=false;
                validate();
                change();
            }
        }
    }
    root.oninput=e=>{
        const el=e.target, key=el.dataset.opt, field=el.dataset.column;
        if(!key&&!field)return;
        dirty=true;
        if(field){
            const names=upload?el.value:parseAliases(el.value);
            columns[field]=names.length===1&&!upload?names[0]:names;
            authored[field]=columns[field];
        }else if(key==='dedup'){
            if(el.value)edits.repayment_dedup_fields=el.value==='tx'?['external_tx_id']:composite;
            else delete edits.repayment_dedup_fields;
        }else if(el.type==='checkbox')edits[key]=el.checked;
        else if(!el.value)delete edits[key];
        else edits[key]=key==='header_row'?Number(el.value):key==='default_currency'?el.value.toUpperCase():el.value;
        if(el===sheet||el===row)return void read();
        validate();
        change();
    };
    if(!upload)$('[data-sample]').onchange=()=>read();
    draw();
    if(upload)read();
    else validate();
    function draft(resolved){
        // Keep aliases and the other import scope when saving a combined rule.
        const merged={...original};
        for(const key of fields(kind)){
            const actual=resolved.columns[key];
            if(!actual)delete merged[key];
            else if(!aliases(original[key]).some(a=>normalize(a)===normalize(actual)))merged[key]=actual;
        }
        return {...resolved,columns:merged};
    }
    return {value,draft,valid:()=>!pending&&!validate(),changed:()=>dirty};
}
