const test=require('node:test'), assert=require('node:assert/strict');
const source=require('node:fs').readFileSync(__dirname+'/../static/js/pages/intervals.js','utf8');
const tools=import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
test('exact micros and basis points reject excess precision',async()=>{
    const {decimal,units}=await tools;
    assert.equal(units('0.000001',6),'1');
    assert.equal(units('19.99',2),'1999');
    assert.equal(decimal(units('9223372036854.775807',6),6),'9223372036854.775807');
    for(const v of ['1e2','-1','1.125','1.2.3'])assert.throws(()=>units(v,2));
});
test('interval country and large amounts survive a visual round trip',async()=>{
    const {serialize,deserialize}=await tools;
    const rows=[{bucket:'A"12',metric:'collected_amount',country:'bo',tiers:[
        {min:'9007199254.740993',min_op:'>',max:'',max_op:'<',bonus:'3.000001'}]}];
    const text=serialize(rows);
    assert.match(text,/"min":9007199254740993/);
    assert.deepEqual(deserialize(text),rows);
    assert.match(text,/"bonus_micros":3000001/);
    assert.deepEqual(Object.keys(JSON.parse(text).entries[0].tiers[0]),['min','min_op','max','max_op','bonus_micros']);
    for(const country of ['all','',null])assert.throws(()=>serialize([{...rows[0],country}]));
    rows[0].tiers[0].bonus='1.0000001';
    assert.throws(()=>serialize(rows));
});
test('signed fixed TL and percent rules round-trip without losing micros',async()=>{
    const {serialize,deserialize,decimal}=await tools;
    const tier={min:'0',min_op:'>=',max:'',max_op:'<',bonus:'-9223372036854.775807'};
    const rows=[{bucket:'D0',metric:'collected_count',country:'ve',tl_mode:'fixed',tiers:[{...tier,tl_bonus:'-0.000001'}]},
        {bucket:'D0',metric:'collected_count',country:'bo',tl_mode:'percent',tl_rate:'10',tiers:[tier]}];
    assert.deepEqual(deserialize(serialize(rows)),rows);
    assert.equal(decimal(-1,6),'-0.000001');
    assert.equal(JSON.parse(serialize(rows)).entries[1].tl_rate_bps,1000);
});
