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
