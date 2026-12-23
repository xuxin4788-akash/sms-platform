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
        {min:'9007199254.740993',min_op:'>',max:'',max_op:'<',rate:'0.01',per:'0.000001',flat:'3'}]}];
    const text=serialize(rows);
    assert.match(text,/"min":9007199254740993/);
    assert.deepEqual(deserialize(text),rows);
});
