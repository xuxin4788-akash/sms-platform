const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('compares paged CDRs with both reports and rejects owner, duration or cutoff drift',async () => {
    const src = fs.readFileSync(path.join(__dirname,'../static/js/app.js'),'utf8');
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
    vm.runInContext(src.slice(src.indexOf('function menuRestriction'),src.indexOf('let roleMenuCatalog')),ctx);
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
