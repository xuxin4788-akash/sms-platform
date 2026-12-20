const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('compares paged CDRs with both reports and rejects owner, duration or cutoff drift',async () => {
    const src = fs.readFileSync(path.join(__dirname,'../static/js/pages/reports.js'),'utf8');
    const route = {country:'mx',until:'2026-12-15 12:17:21',status:'partial',usd_per_minute:'0.05',increment_seconds:60,rated_seconds:30060,estimate_usd:'25.050000',first:'2026-12-15 00:00:00',
        groups:[{state:'matched',owner_id:17,owner_name:'AK-MX',calls:501,connected:501,seconds:1002,rated_seconds:30060,estimate_usd:"25.050000"}]};
    const row = {binding:'matched',extension:'12',team_id:17,team:'AK-MX',account_id:4,account:'a'};
    let change = {};
    const ctx = vm.createContext({URLSearchParams,escapeHtml:String,async api(path) {
        const url = new URL(path,'https://test.invalid');
        const page = Number(url.searchParams.get('page'));
        return {report_source:'archive',country:'mx',through_ve:route.until,
            total:501,page,records:Array(page===1?500:1).fill({...row,respuesta:'yes',duracion_seg:2}),
            rows:[{...row,total:501,contestadas:501,duracion_total_seg:1002,...change}]};
    }});
    vm.runInContext(src.slice(src.indexOf('async function compareVoiceReports'),src.indexOf('async function renderSettlement')),ctx);
    const run = () => ctx.compareVoiceReports(route,'2026-12-15','2026-12-15');
    assert.match(await run(),/501/);
    assert.match(ctx.infinityBasisHtml([route],'2026-12-15','2026-12-15'),/Comparar 3 informes/);
    assert.match(ctx.infinityBasisHtml([route]),/25\.050000/);
    await assert.rejects(ctx.compareVoiceReports({...route,increment_seconds:1},'a','b'),/Diferencia/);
    await assert.rejects(ctx.compareVoiceReports({...route,estimate_usd:'25.050001'},'a','b'),/importe USD/);
    await assert.rejects(ctx.compareVoiceReports({...route,groups:[{...route.groups[0],estimate_usd:'25.049999'}]},'a','b'),/importe USD/);
    const employee = {account_id:4,names:['Alice'],extensions:['12'],calls:501,connected:501,seconds:1002,
        connected_seconds:1002,rated_seconds:30060,estimate_usd:'25.050000'};
    route.groups[0].staff = [employee];
    assert.match(await run(),/501/);
    assert.match(ctx.infinityBasisHtml([route]),/Alice/);
    employee.account_id=5;
    await assert.rejects(run(),/empleado/);
    employee.account_id=4;
    employee.estimate_usd='25.000000';
    await assert.rejects(run(),/importe USD/);
    employee.estimate_usd='25.050000';
    change={account_id:9};
    await assert.rejects(run(),/Diferencia/);
    change={duracion_total_seg:999};
    await assert.rejects(run(),/Diferencia/);
    await assert.rejects(ctx.compareVoiceReports({...route,until:'later'},'a','b'),/corte/);
});

test('selected restricted menus are inert and recover when admin logs in', () => {
    const src = fs.readFileSync(path.join(__dirname,'../static/js/app.js'),'utf8');
    const links = ['role-permissions','voice-cdr','email'].map(page => ({
        dataset:{page},style:{},setAttribute(k,v){this[k]=v},removeAttribute(k){delete this[k]}
    }));
    const ctx = vm.createContext({document:{querySelectorAll:()=>links}});
    vm.runInContext(src.slice(src.indexOf('function menuRestriction'),src.indexOf('const roleMenuCatalog')),ctx);
    ctx.applyRoleSidebar('team_admin',['role-permissions','voice-cdr'],[]);
    assert.equal(links[0].style.display,'flex');
    assert.equal(links[0].href,undefined);
    assert.equal(links[1].href,'#/voice-cdr');
    assert.equal(links[2].style.display,'none');
    ctx.applyRoleSidebar('data_agent',['voice-cdr'],[]);
    assert.equal(links[1].href,undefined);
    ctx.applyRoleSidebar('admin',null,[]);
    assert.equal(links[0].href,'#/role-permissions');
    assert.equal(links[0]['aria-disabled'],undefined);
});

test('archive shows current coverage independently for each country', async () => {
    const source = fs.readFileSync(path.join(__dirname,'../static/js/access.js'),'utf8');
    const input = () => ({parentElement:{style:{}},style:{}});
    const form = {elements:{view:{},start:input(),end:input(),q:input()}};
    const output = {isConnected:true,querySelectorAll:()=>[]};
    const container = {querySelector: selector=>({form,section:output}[selector] || {})};
    const ctx = vm.createContext({state:{user:{role:'admin'}},URLSearchParams,
        todayLocalStr:()=> '2026-12-15',escapeHtml:String,container,
        api:async()=>({rows:[],total:0,matched:0,answered:0,seconds:0,progress:[
            {country:'pe',status:'recent',until:'2026-12-15 13:59:05',lag_minutes:2},
            {country:'ar',status:'delayed',until:'2026-12-15 13:36:05',lag_minutes:25},
            {country:'co',status:'not_synced',until:null,lag_minutes:null}
        ]})});
    vm.runInContext(source.slice(source.indexOf('function renderOperations('),
        source.indexOf('function bulkStaffControls('))+"\nrenderOperations(container,'archive')",ctx);
    await new Promise(resolve=>setImmediate(resolve));
    assert.match(output.innerHTML,/PE · Al día.*13:59:05 VE · 2 min/);
    assert.match(output.innerHTML,/AR · Con retraso.*13:36:05 VE · 25 min/);
    assert.match(output.innerHTML,/CO · Sin sincronizar/);
    assert.doesNotMatch(output.innerHTML,/null min/);
});

test('agent overview uses weighted rates and distinguishes missing permissions from zero activity',()=>{
    const src = fs.readFileSync(path.join(__dirname,'../static/js/access.js'),'utf8');
    const ctx = vm.createContext({});
    vm.runInContext(src.slice(src.indexOf('function agentRollup'),src.indexOf('async function renderAgentReport')),ctx);
    const totals = ctx.agentRollup([{calls:9,answered:1,sms:0},{calls:1,answered:1}]);
    assert.equal(totals.rate,20);
    assert.equal(totals.sms,0);
    assert.equal(totals.mail,undefined);
});

test('effective grants override stale role entries without widening data agent access', () => {
    const src = fs.readFileSync(path.join(__dirname,'../static/js/app.js'),'utf8');
    const links = ['settlement','agent-report','send','email','groups','email-records-team','voice-cdr'].map(page => ({
        dataset:{page},style:{},setAttribute(k,v){this[k]=v},removeAttribute(k){delete this[k]}
    }));
    const ctx = vm.createContext({document:{querySelectorAll:()=>links}});
    vm.runInContext(src.slice(src.indexOf('function menuRestriction'),src.indexOf('const roleMenuCatalog')),ctx);
    const visible = () => links.filter(x=>x.style.display==='flex' && x.href).map(x=>x.dataset.page);
    const all = links.map(x=>x.dataset.page);
    ctx.applyRoleSidebar('team_admin',[],['agent-report'],true);
    assert.deepEqual(visible(),['settlement','agent-report']);
    ctx.applyRoleSidebar('team_admin',all,[],false,false,['email','send']);
    assert.deepEqual(visible(),['voice-cdr']);
    ctx.applyRoleSidebar('team_admin',null,[],true);
    assert.deepEqual(visible(),['settlement','voice-cdr']);
    ctx.applyRoleSidebar('data_agent',all,['agent-report'],true,true);
    assert.deepEqual(visible(),['agent-report','voice-cdr']);
    ctx.applyRoleSidebar('admin',all,[]);
    assert.deepEqual(visible(),all);
});
