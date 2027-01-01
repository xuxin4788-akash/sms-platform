const test=require('node:test'), assert=require('node:assert/strict');
const source=require('node:fs').readFileSync(__dirname+'/../static/js/pages/payroll.js','utf8');
const page=import('data:text/javascript;base64,'+Buffer.from(source.replace(/^import .*$/gm,'')).toString('base64'));
const base={lead_id:7,lead_name:'Ana',country:'ve',number:'A01',full_name:'José',binance_id:'001',
    base_total_micros:4,bonus_total_micros:2,allowance_total_micros:1,deduction_total_micros:2,
    net_total_micros:5,pending_unbind_count:1};
const data={hints:{unmatched_count:8},entries:[base,
    {...base,number:'B02',country:'bo',net_total_micros:12,pending_unbind_count:0},
    {...base,number:'C03',lead_id:null,binance_id:null,net_total_micros:'9007199254740993'}]};

test('payroll filters by team report fields without mutating the source',async()=>{
    const {filterReport}=await page;
    for(const filter of [{q:' a01 '},{q:' JOSÉ ',country:'ve',lead_id:'7'},{q:'001',pending_unbind:'1'}]){
        const result=filterReport(data,filter);
        assert.deepEqual(result.entries,[base]);
        assert.equal(result.summary.bo_bob.count,0);
        assert.equal(result.hints.unmatched_count,8);
    }
    assert.equal(filterReport(data,{lead_id:'0'}).entries[0].number,'C03');
    assert.equal(data.entries.length,3);
});

test('payroll groups by lead and currency and sums micros exactly',async()=>{
    const {filterReport}=await page;
    const {groups,summary:{ve_usdt:ve,bo_bob:bo}}=filterReport(data,{});
    assert.equal(groups.length,3);
    assert.deepEqual(groups.map(g=>[g.currency,g.net_total_micros]),
        [['USDT',5n],['BOB',12n],['USDT',9007199254740993n]]);
    assert.equal(ve.net_total_micros,9007199254740998n);
    assert.equal(ve.pending_unbind_count,2);
    assert.equal(bo.net_total_micros,12n);
});

test('filtered points salary uses exact period denominator and signed TL',async()=>{
    const {filterReport}=await page;
    const report={entries:[{...base,rank_total_micros:9,tl_bonus_micros:-12,actual_points_hundredths:150}],
        groups:[{lead_id:7,country:'ve',period_points_target_hundredths:700,period_base_micros:700}]};
    const [group]=filterReport(report,{country:'ve'}).groups;
    assert.equal(group.points_salary_micros,150n);
    assert.equal(group.lead_total_micros,138n);
    assert.equal(group.rank_total_micros,9n);
});

test('monthly denominator and protected salary survive employee filters and empty groups',async()=>{
    const {filterReport}=await page;
    const config={lead_id:7,country:'ve',pay_mode:'points',period_base_micros:600000000,
        period_points_target_hundredths:15000,points_denominator_hundredths:31000,count:2};
    const report={entries:[{...base,actual_points_hundredths:15000,tl_bonus_micros:13},
        {...base,number:'B02',actual_points_hundredths:1000,tl_bonus_micros:10}],groups:[config]};
    const [points]=filterReport(report,{q:'A01'}).groups;
    assert.equal(points.points_salary_micros,290322580n);
    assert.equal(points.lead_total_micros,290322593n);
    const protectedPay={...config,pay_mode:'protected',points_salary_micros:'9007199254740993',
        lead_worked_days_halves:29,period_base_days:31,points_denominator_hundredths:0};
    report.groups=[protectedPay,{...protectedPay,lead_id:8,count:0}];
    const [filtered]=filterReport(report,{q:'A01'}).groups;
    assert.equal(filtered.lead_total_micros,9007199254741006n);
    const [empty]=filterReport(report,{lead_id:'8'}).groups;
    assert.equal(empty.count,0);
    assert.equal(empty.lead_total_micros,9007199254740993n);
    for(const filter of [{q:'A01'},{pending_unbind:'1'},{country:'bo'}])
        assert.equal(filterReport(report,{lead_id:'8',...filter}).groups.length,0);
});

test('daily rates use the rule metric or counts when there is no assigned amount',async()=>{
    const {displayedRate,rankLabel}=await page;
    const row={assigned_amount_micros:10,assigned_count:68,count_recovery_rate_bps:735,recovery_rate_bps:1000,internal_candidate:true};
    assert.equal(displayedRate(row),1000);
    assert.equal(displayedRate({...row,assigned_amount_micros:'0'}),735);
    assert.equal(displayedRate({...row,metric:'count_recovery_rate'}),735);
    assert.equal(rankLabel({...row,external_candidate:true}),'Top1 · Todos los equipos');
    assert.equal(rankLabel({...row,external_candidate:false}),'Top2 · Equipo');
    assert.equal(rankLabel({...row,external_candidate:null}),'Primer puesto');
    assert.equal(rankLabel({internal_candidate:false,external_candidate:false}),'');
});

test('half pay preserves zero and integer precision, holiday edits use the single award',async()=>{
    const {halfBase,rankBase}=await page;
    assert.equal(halfBase({rate_micros:'9007199254740995',custom_base_micros:null}),4503599627370497n);
    assert.equal(halfBase({rate_micros:7,custom_base_micros:0}),0n);
    assert.equal(rankBase({rank_base_micros:39,rank_bonus_micros:78}),39);
});
