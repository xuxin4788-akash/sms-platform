const test=require('node:test'),assert=require('node:assert/strict');
const source=require('node:fs').readFileSync(__dirname+'/../static/js/pages/mapping.js','utf8');
const tools=import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));

test('mapping keeps advanced options and alternate names without altering the source',async()=>{
    const {parseAliases,serialize}=await tools;
    const columns={external_case_id:parseAliases(' Caso, ID caso，Caso, '),principal:'Saldo',paid_amount:'Pago'};
    assert.deepEqual(columns.external_case_id,['Caso','ID caso']);
    const spec={columns,header_row:4,bucket_ranges:[{min_dpd:0,max_dpd:7,name:'A'}],
        skip_summary_rows:false,repayment_dedup_fields:['external_tx_id'],date_formats:['%d/%m/%Y']};
    assert.deepEqual(serialize(spec,columns),spec);
    const changed=serialize(spec,{...columns,principal:'Capital'});
    assert.equal(changed.columns.principal,'Capital');
    assert.equal(spec.columns.principal,'Saldo');
    assert.deepEqual(changed.bucket_ranges,spec.bucket_ranges);
});

test('column collisions respect normalized aliases and each import scope',async()=>{
    const {conflict,serialize}=await tools;
    const columns={external_case_id:'Caso',total_due:'Monto',paid_amount:'Monto'};
    assert.equal(conflict(columns),false);
    assert.equal(conflict({...columns,currency:['Moneda','Mónto']}),true);
    assert.equal(conflict({...columns,principal:'mon-to'},'repayment'),false);
    assert.deepEqual(serialize({},columns,'assignment').columns,{external_case_id:'Caso',total_due:'Monto'});
    assert.deepEqual(serialize({},columns,'repayment').columns,{external_case_id:'Caso',paid_amount:'Monto'});
});

test('existing rule aliases take precedence over built-in suggestions',async()=>{
    const {resolveColumns}=await tools;
    const spec={columns:{external_case_id:['Exp','id-caso'],principal:'Saldo',paid_date_ve:'Paid Date'}};
    const probe={headers:['ID CASO','Saldo','paid_date','Pago'],
        suggested:{total_due:'Saldo',paid_at:'paid_date',paid_amount:'Pago'}};
    assert.deepEqual(resolveColumns(spec,'assignment',probe),{external_case_id:'ID CASO',principal:'Saldo'});
    assert.deepEqual(resolveColumns(spec,'repayment',probe),{external_case_id:'ID CASO',paid_date_ve:'paid_date',paid_amount:'Pago'});
});

test('clearing a suggestion survives probes and drafts, selecting it again restores it',async()=>{
    const {mappingState,resolveColumns}=await tools;
    const spec={columns:{external_case_id:['Caso','Ref'],paid_amount:'Pago'},ignored_columns:['paid_at']};
    const probe={headers:['Caso','Saldo'],suggested:{external_case_id:'Caso',total_due:'Saldo'}};
    const state=mappingState(spec,'assignment');
    state.detect(probe,'');
    assert.equal(state.changed(),false);
    assert.equal(state.columns.total_due,'Saldo');
    state.select('total_due','');
    assert.equal(state.changed(),true);
    assert.deepEqual(state.value().ignored_columns,['total_due']);
    assert.equal(resolveColumns(state.value(),'assignment',probe).total_due,undefined);
    state.detect(probe,'');
    assert.equal(state.columns.total_due,undefined);
    const draft=state.draft(state.value());
    assert.deepEqual(draft.columns,spec.columns);
    assert.deepEqual(draft.ignored_columns,['total_due','paid_at']);
    state.select('total_due','Saldo');
    assert.equal(state.value().ignored_columns,undefined);
    assert.deepEqual(state.draft(state.value()).ignored_columns,['paid_at']);
    assert.deepEqual(spec.ignored_columns,['paid_at']);
});

test('only missing columns of this import scope require override and a notice',async()=>{
    const {mappingState}=await tools;
    const spec={columns:{external_case_id:'Caso',phone:'Contacto',paid_at:'Fecha'}};
    const state=mappingState(spec,'assignment');
    state.detect({headers:['Caso','Contacto'],suggested:{}},'');
    assert.deepEqual(state.unmatched,[]);
    assert.equal(state.changed(),false);
    state.detect({headers:['Caso','Teléfono'],suggested:{phone:'Teléfono'}},'');
    assert.deepEqual(state.unmatched,['phone']);
    assert.equal(state.changed(),true);
    assert.deepEqual(state.value(),{columns:{external_case_id:'Caso'},ignored_columns:['phone']});
    state.select('phone','Teléfono');
    assert.equal(state.value().ignored_columns,undefined);
    assert.equal(state.value().columns.phone,'Teléfono');
});

test('switching from XLSX to CSV clears the saved sheet without changing the original',async()=>{
    const {mappingState}=await tools;
    const spec={sheet_name:'Pagos',ignored_columns:['paid_at']};
    const state=mappingState(spec,'');
    const probe={headers:['Fecha'],suggested:{paid_at:'Fecha'}};
    state.detect(probe,'Pagos');
    assert.equal(state.value().sheet_name,'Pagos');
    state.detect(probe,'');
    assert.equal(state.value().sheet_name,undefined);
    assert.equal(state.columns.paid_at,undefined);
    assert.equal(spec.sheet_name,'Pagos');
});

test('rule labels distinguish rule names from personal names',()=>{
    const read=path=>require('node:fs').readFileSync(__dirname+'/../static/js/'+path,'utf8');
    const page=read('pages/cases.js');
    assert.match(page,/<label>Nombre de la regla<input name="name"/);
    assert.match(page,/'Vigencia desde','Nombre de la regla','Versión'/);
    assert.match(read('labels.js'),/['"]Nombre de la regla['"]:\s*['"]规则名称['"]/);
});

test('daily summary maps agent instead of case, shares bucket and freezes extension choice',async()=>{
    const {mappingState,conflict}=await tools;
    const spec={columns:{external_case_id:'Caso',bucket:'账龄',paid_amount:'回款金额'}};
    const state=mappingState(spec,'daily_summary');
    state.detect({headers:['账龄','催收员姓名','回款金额'],suggested:{raw_agent_ref:'催收员姓名',collected_amount:'回款金额'}},'');
    assert.deepEqual(state.unmatched,[]);
    state.edits.include_extensions=true;
    assert.deepEqual(state.value(),{include_extensions:true,columns:{
        raw_agent_ref:'催收员姓名',bucket:'账龄',collected_amount:'回款金额'}});
    assert.equal(conflict(state.draft(state.value()).columns),false);
    assert.equal(conflict({...state.columns,extension_amount:'回款金额'},'daily_summary'),true);
});

test('remembered header names win, missing ones use unclaimed suggestions',async()=>{
    const {mappingState}=await tools;
    const state=mappingState({columns:{principal:'Custom',external_case_id:'Old'}},'assignment',true);
    state.detect({headers:['Caso','Saldo','Custom'],suggested:{external_case_id:'Caso',principal:'Saldo'}},'');
    assert.equal(state.columns.principal,'Custom');
    assert.equal(state.columns.external_case_id,'Caso');
    assert.equal(state.changed(),true);
});
