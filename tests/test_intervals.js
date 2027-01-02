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
    const rows=[{bucket:'A"12',metric:'collected_amount',country:'bo',tl_mode:'percent',tl_rate:'10',tiers:[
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
test('country overrides copied TL fields and duplicate keys require an explicit revision',async()=>{
    const {serialize,conflicts,fingerprint}=await tools;
    const ve={bucket:'S1',country:'ve',metric:'collected_count',tl_mode:'percent',tl_rate:'5',
        tiers:[{min:'0',min_op:'>=',max:'',bonus:'-2',tl_bonus:'-1'}]};
    const bo={...ve,country:'bo'};
    const [a,b]=JSON.parse(serialize([ve,bo])).entries;
    assert.equal(a.tl_mode,'fixed');
    assert.equal(a.tiers[0].tl_bonus_micros,-1000000);
    assert.ok(!('tl_rate_bps' in a));
    assert.equal(b.tl_rate_bps,1000);
    assert.ok(!('tl_bonus_micros' in b.tiers[0]));
    assert.throws(()=>serialize([ve,{...ve,bucket:' S1 '}]),/No se permiten/);
    const owners=new Map([[fingerprint('C',ve),'v2']]);
    assert.ok(conflicts([ve],'C',owners));
    assert.ok(conflicts([ve],'C',owners,'v1'));
    assert.ok(!conflicts([ve],'C',owners,'v2'));
    assert.ok(!conflicts([ve],'D',owners));
    assert.ok(!conflicts([bo],'C',owners));
});

test('Excel thresholds become adjacent exact half-open tiers in both currencies',async()=>{
    const {parseExcel,isStaircase,serialize,deserialize}=await tools;
    const metric='amount_recovery_rate';
    const tiers=parseExcel(' 0 %\t -1.000001 \t-0.1\r\n15.01%\t2\t0\r\n18\t3\t1\n',metric,'ve');
    const bo=parseExcel('0\t-1\n15.01%\t2\t10%',metric,'bo');
    const text=serialize([{bucket:'S',country:'ve',metric,tiers},{bucket:'S',country:'bo',metric,tiers:bo}]);
    const [a,b]=JSON.parse(text).entries;
    assert.deepEqual(a.tiers.map(r=>[r.min,r.min_op,r.max,r.max_op]),[
        [0,'>=',1501,'<'],[1501,'>=',1800,'<'],[1800,'>=',null,null]]);
    assert.equal(a.tiers[0].bonus_micros,-1000001);
    assert.equal(a.tiers[0].tl_bonus_micros,-100000);
    assert.equal(b.tl_rate_bps,1000);
    assert.ok(b.tiers.every(t=>!('tl_bonus_micros' in t)));
    assert.ok(isStaircase(deserialize(text)[0].tiers,metric));
    assert.equal(serialize(deserialize(text)),text);
    assert.throws(()=>serialize([a,a]),/No se permiten/);
});

test('invalid pastes and out-of-order thresholds fail without sorting or rounding',async()=>{
    const {parseExcel}=await tools;
    for(const text of ['','1','1\t2\t3\t4','2\t1\n1\t2','1\t1\n1.00\t2','1\tbad','1\t2\tbad',
        '0.0000001\t2',Array.from({length:101},(_,i)=>i+'\t1').join('\n')]){
        assert.throws(()=>parseExcel(text,'collected_amount','ve'));
    }
});

test('custom bounds, gaps and open endpoints remain editable without conversion',async()=>{
    const {isStaircase,serialize,deserialize}=await tools;
    const metric='collected_count';
    const tiers=[{min:'',min_op:'>=',max:'3',max_op:'<=',bonus:'-4'},
        {min:'3',min_op:'>',max:'8',max_op:'<',bonus:'1'}];
    const text=serialize([{bucket:'T',country:'ve',metric,tiers}]);
    assert.equal(serialize(deserialize(text)),text);
    assert.equal(isStaircase(tiers,metric),false);
    const start={min:'0',min_op:'>=',max:'2',max_op:'<'};
    assert.equal(isStaircase([start,{min:'3',min_op:'>=',max:''}],metric),false);
    assert.equal(isStaircase([start],metric),false);
});

test('stage catalog orders each client and deduplicates active team codes',async()=>{
    const {stageOptions}=await tools;
    const stage=(client_id,code,sort_order=0,name=code)=>({client_id,code,name,sort_order,is_active:true,client_active:true});
    const stages=[stage('a','A',1),stage('a','B',0,'Beta'),stage('b','A'),stage('b','C'),
        {...stage('a','D'),is_active:false},{...stage('c','E'),client_active:false}];
    assert.deepEqual(stageOptions(stages,'a'),[['B','B · Beta'],['A','A']]);
    assert.deepEqual(stageOptions(stages,''),[['A','A'],['B','B'],['C','C']]);
    assert.deepEqual(stageOptions(stages,'c'),[]);
});

test('a later effective date is a distinct bonus schedule',async()=>{
    const {fingerprint,conflicts}=await tools;
    const entry={bucket:'S1',country:'ve'};
    const owners=new Map([[fingerprint('ac',entry,'2026-01-05'),'r']]);
    assert.equal(conflicts([entry],'ac',owners,null,new Set(),'2026-01-05'),true);
    assert.equal(conflicts([entry],'ac',owners,null,new Set(),'2026-01-06'),false);
});
