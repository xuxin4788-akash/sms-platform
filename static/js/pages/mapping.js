// The rule editor keeps aliases and advanced settings. Uploads resolve one header per field.
export const groups={
    common:{external_case_id:'ID del caso *',raw_agent_ref:'Número o cuenta del gestor',currency:'Moneda'},
    daily_summary:{work_date_ve:'Fecha del informe',department:'Departamento',team_group:'Grupo de trabajo',
        assigned_count:'Casos asignados',assigned_amount:'Monto asignado',followed_count:'Casos con seguimiento',
        collected_count:'Pagos del día',collected_amount:'Monto cobrado del día',extension_count:'Prórrogas del día',
        extension_amount:'Monto prorrogado',reported_rate:'Tasa informada'},
    assignment:{total_due:'Total adeudado',principal:'Capital',assigned_date:'Fecha de asignación',
        bucket:'Tramo del caso',dpd:'Días de mora',due_date:'Fecha de vencimiento'},
    optional:{debtor_name:'Nombre del deudor',phone:'Teléfono',identity:'Documento de identidad'},
    repayment:{paid_amount:'Importe pagado *',paid_at:'Fecha y hora del pago',paid_date_ve:'Día del pago (VE)',external_tx_id:'ID de transacción'}
};
const titles={daily_summary:'Resumen diario',common:'Campos comunes',assignment:'Asignaciones',optional:'Datos opcionales del deudor',repayment:'Pagos'};
const scopes=kind=>Object.keys(groups).filter(g=>!kind||g==='common'||g===kind||(kind==='assignment'&&g==='optional'));
function groupFields(group,kind){
    if(kind==='daily_summary'&&group==='common')return {raw_agent_ref:'Número o cuenta del gestor *',
        currency:groups.common.currency,bucket:groups.assignment.bucket};
    return groups[group];
}
const fields=kind=>scopes(kind).flatMap(g=>Object.keys(groupFields(g,kind)));
const normalize=s=>s.toLowerCase().normalize('NFKD').replace(/[^a-z0-9\u4e00-\u9fff]/g,'');
export const aliases=value=>Array.isArray(value)?value:value?[value]:[];
export const parseAliases=text=>[...new Set(text.split(/[,，]/).map(v=>v.trim()).filter(Boolean))];

export function conflict(columns,kind){
    if(!kind)return conflict(columns,'assignment')||conflict(columns,'repayment')||conflict(columns,'daily_summary');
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

export function resolveColumns(spec,kind,{headers,suggested},remembered=false){
    const selected={}, used=new Set();
    const eligible=fields(kind).filter(key=>!spec.ignored_columns?.includes(key));
    const byName=new Map(headers.map(v=>[normalize(v),v]));
    for(const key of eligible){
        const names=aliases(spec.columns?.[key]);
        if(!names.length)continue;
        selected[key]=names.map(n=>byName.get(normalize(n))).find(Boolean)||'';
        used.add(selected[key]);
    }
    for(const key of eligible){
        if((!(key in selected)||((remembered||kind==='daily_summary')&&!selected[key]))&&suggested[key]&&!used.has(suggested[key]))selected[key]=suggested[key];
    }
    return selected;
}

export function serialize(spec,columns,kind){
    const result={...spec,columns:{}};
    const ignored=[];
    for(const key of fields(kind)){
        if(aliases(columns[key]).length)result.columns[key]=columns[key];
        else if(spec.ignored_columns?.includes(key))ignored.push(key);
    }
    if(ignored.length)result.ignored_columns=ignored;
    else delete result.ignored_columns;
    return result;
}

// Keep the saved rule immutable. The probe may run repeatedly as the sheet changes.
export function mappingState(spec,kind,remembered=false){
    const original=spec.columns||{}, authored={...original};
    const edits={...spec}, ignored=new Set(spec.ignored_columns);
    let columns={...original}, dirty=false, unmatched=[];
    function detect(info,sheet){
        if(!sheet)delete edits.sheet_name;
        const matches=resolveColumns({columns:authored,ignored_columns:[...ignored]},kind,info,remembered);
        columns=kind?matches:{...matches,...authored};
        if(kind){
            const saved=resolveColumns(spec,kind,info);
            unmatched=fields(kind).filter(k=>original[k]&&(!saved[k]||!aliases(original[k]).some(a=>normalize(a)===normalize(saved[k]))));
        }
    }
    function select(key,value){
        dirty=true;
        columns[key]=authored[key]=value;
        if(value)ignored.delete(key);
        else if(kind)ignored.add(key);
    }
    function value(){
        // A missing explicit alias must not fall back to a similarly named built-in column.
        return serialize({...edits,ignored_columns:[...ignored,...unmatched]},columns,kind);
    }
    function draft(resolved){
        const merged={...original};
        for(const key of fields(kind)){
            const actual=resolved.columns[key];
            if(!actual)delete merged[key];
            else if(!aliases(original[key]).some(a=>normalize(a)===normalize(actual)))merged[key]=actual;
        }
        return serialize({...resolved,ignored_columns:[...ignored,...unmatched]},merged);
    }
    return {edits,detect,select,value,draft,get columns(){return columns;},
        get unmatched(){return unmatched;},changed:()=>dirty||unmatched.length>0};
}

const composite=['external_case_id','paid_date_ve','paid_amount_micros'];
const clash='Dos campos usan la misma columna.';
const duplicate='Hay encabezados duplicados. Corrija el archivo.';
const missing='Revise los campos obligatorios y la fecha del pago.';

export function mappingEditor(root,{kind='',spec={},probe,change,file,ruleId}){
    const $=q=>root.querySelector(q);
    const upload=!!kind;
    const state=mappingState(spec,kind,!!ruleId);
    const {edits,value}=state;
    let optionsChanged=false, generation=0, problem='', pending=false, detected=false;
    root.innerHTML=`<legend>Columnas del archivo</legend>
        ${upload?'':'<label>Archivo de muestra<input type="file" accept=".csv,.xlsx" data-sample></label>'}
        <label>Hoja<select data-opt="sheet_name"></select></label>
        <label>Fila de encabezados<input data-opt="header_row" type="number" min="1" max="50000" placeholder="Automático"></label>
        <label>Separador decimal<select data-opt="decimal_sep"><option value="">Automático</option><option>.</option><option>,</option></select></label>
        <label>Moneda predeterminada<input data-opt="default_currency" maxlength="3" pattern="[A-Za-z]{3}" placeholder="USD"></label>
        <label><input type="checkbox" data-opt="skip_summary_rows">Omitir totales</label>
        <label><input type="checkbox" data-opt="match_extension">Permitir coincidencia por extensión</label>
        ${!kind||kind==='daily_summary'?'<label><input type="checkbox" data-opt="include_extensions">Incluir prórrogas en cobros</label>':''}
        ${kind&&kind!=='repayment'?'':'<label>Deduplicación de pagos<select data-opt="dedup"><option value="">Automático</option><option value="combo">Combinación de caso, día e importe</option><option value="tx">Exigir ID de transacción</option></select></label>'}
        <p data-map-status role="status"></p>
        <p data-map-notice role="status" hidden><span>Algunas columnas cambiaron. Revise la selección.</span> <strong translate="no"></strong></p><div data-columns></div>
        ${upload?'':'<details><summary>JSON avanzado</summary><pre translate="no"></pre></details>'}`;
    const opt=key=>$('[data-opt="'+key+'"]');
    const sheet=opt('sheet_name'), row=opt('header_row'), status=$('[data-map-status]');
    const initial={skip_summary_rows:true,...spec,dedup:spec.repayment_dedup_fields?.length===1?'tx':spec.repayment_dedup_fields?'combo':''};
    sheet.add(new Option('Automático',''));
    if(spec.sheet_name)sheet.add(new Option(spec.sheet_name,spec.sheet_name));
    for(const el of root.querySelectorAll('[data-opt]')){
        const value=initial[el.dataset.opt];
        if(el.type==='checkbox')el.checked=!!value;
        else el.value=value??'';
    }
    function validate(){
        const {columns,unmatched}=state;
        const notice=$('[data-map-notice]');
        notice.hidden=pending||!!problem||!unmatched.length;
        notice.querySelector('strong').textContent=unmatched.join(', ');
        const daily=kind==='daily_summary';
        const invalid=upload&&(!detected||(daily?
            !columns.raw_agent_ref||!(columns.assigned_count||columns.collected_count||columns.collected_amount):
            !columns.external_case_id||kind==='repayment'&&
            (!columns.paid_amount||!(columns.paid_at||columns.paid_date_ve)||opt('dedup').value==='tx'&&!columns.external_tx_id)));
        const error=problem||(conflict(columns,kind)?clash:invalid?(daily?'Indique el gestor y al menos una cifra de asignaciones o cobros.':missing):'');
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
        const {columns}=state;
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
            for(const [key,title] of Object.entries(groupFields(group,kind))){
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
        if(upload&&ruleId)data.set('rule_version_id',ruleId);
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
            state.detect(info,sheet.value);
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
        if(key)optionsChanged=true;
        if(field){
            const names=upload?el.value:parseAliases(el.value);
            state.select(field,names.length===1&&!upload?names[0]:names);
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
    return {value,draft:state.draft,valid:()=>!pending&&!validate(),changed:()=>optionsChanged||state.changed()};
}
