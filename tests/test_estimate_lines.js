const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname,'../static/js/pages/reports.js'),'utf8');
const ctx = vm.createContext({});
vm.runInContext(src.slice(src.indexOf('function estimateUnits'),src.indexOf('function renderSettlementLines')),ctx);

test('settlement detail keeps past team and country, separates pending calls and excludes local voice',()=>{
    const e = {names:['Ana'],account_id:7,extensions:['007'],calls:1,connected:1,seconds:21,rated_seconds:60,estimate_usd:'0.050000'};
    const group = {...e,state:'matched',owner_id:1,owner_name:'old',staff:[e]};
    const pending = {...e,state:'unknown',staff:[],estimate_usd:'0.050000'};
    const data = {teams:[{team_id:2,team_username:'new',sms_cost:1.22,mail_cost:0.01,legacy_cost:0.03}],accounts:[{user_id:7,username:'Ana',country:'pe',team_id:2,
        sms_cost:1.22,mail_cost:0.01,legacy_cost:0.03,voice_cost:100}],pool:{sms_total:1,sms_cost:1},
        infinity_basis:[{country:'mx',usd_per_minute:'0.05',groups:[group,pending]}],
        infinity_preview:{total:{estimate_usd:'0.100000'},combined:{total:{combined:'2.360000'}},
            teams:[{owner_id:1,calls:1,rated_seconds:60,estimate_usd:'0.050000'}],
            pending:{owner_id:null,calls:1,rated_seconds:60,estimate_usd:'0.050000'}}};
    const {rows,balanced} = ctx.settlementLines(data);
    assert.equal(balanced,true);
    assert.equal(rows.length,4);
    assert.equal(ctx.estimateText(rows.find(r=>r.team==='2' && r.country==='PE').voice),'0.000000');
    assert.equal(ctx.estimateText(rows.find(r=>r.team==='1' && r.country==='MX').voice),'0.050000');
    assert.equal(ctx.sumSettlement(rows.filter(r=>r.account==='7')).calls,1);
    e.estimate_usd='0.000000';
    assert.equal(ctx.settlementLines(data).balanced,false);
});
test('filtered Colombian totals round only once and CSV escapes spreadsheet formulas',()=>{
    const rate=ctx.estimateUnits('0.01');
    assert.equal(ctx.estimateText(rate*3n),'0.000500');
    assert.equal(ctx.estimateCsv([['=1+2','a,"b',' @foo']]),'\uFEFF"\'=1+2","a,""b","\' @foo"');
});

test('team posted totals include local voice even without an Infinity quote and reject drift',()=>{
    const data = {scope:'team',teams:[{team_id:2,team_username:'leader',total_cost:2.35}],
        accounts:[{user_id:7,username:'U',country:'mx',team_id:2,sms_cost:1.22,
                   mail_cost:0.01,legacy_cost:0.02,voice_cost:1.10}],
        infinity_basis:[],infinity_preview:{combined:null},summary:{total_cost:2.35}};
    const {rows,balanced} = ctx.settlementLines(data);
    assert.equal(balanced,true);
    const r=ctx.sumSettlement(rows);
    assert.equal(ctx.estimateText(r.sms+r.mail+r.legacy+r.local),'2.350000');
    assert.equal(ctx.estimateText(r.voice),'0.000000');
    data.summary.total_cost=2.34;
    assert.equal(ctx.settlementLines(data).balanced,false);
});
