const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const src = ['app','pages/sms','pages/voice-filters','pages/voice'].map(name =>
    fs.readFileSync(path.join(__dirname, '../static/js/'+name+'.js'), 'utf8')).join('\n');
function block(start, end) {
    const i = src.indexOf(start);
    const j = src.indexOf(end, i);
    assert.ok(i >= 0 && j > i);
    return src.slice(i, j);
}

test('late group response cannot switch recipients or overwrite manual input', async () => {
    const calls = [];
    const preview = {isConnected:true};
    const state = {sendPhones:['manual'], sendMode:'group'};
    const ctx = vm.createContext({state, refreshSmsQuotaUI(){},
        document:{getElementById:()=>preview, querySelectorAll:()=>[{value:'checked'}]},
        api:url=>new Promise(resolve=>calls.push(phone=>resolve({contacts:[{phone,id:phone==='new'?2:1}]})))});
    vm.runInContext(block('let groupRequest', 'function loadTemplateContent') +
                    block('function getSendPhones()', 'function showBatchImportModal'),ctx);
    const old = ctx.loadGroupContacts('1');
    const current = ctx.loadGroupContacts('2');
    assert.equal(ctx.getSendPhones().length,0);
    calls[1]('new');
    await current;
    calls[0]('old');
    await old;
    assert.deepEqual([...ctx.getSendPhones()],['new']);
    assert.deepEqual([...state.groupContactIds],[2]);
    state.sendMode='contacts';
    assert.deepEqual([...ctx.getSendPhones()],['checked']);
    state.sendMode='manual';
    assert.deepEqual([...ctx.getSendPhones()],['manual']);
    await ctx.loadGroupContacts('');
    state.sendMode='group';
    assert.equal(ctx.getSendPhones().length,0);
});

test('auto-applied day changes never submit a reversed date range', () => {
    const ctx = vm.createContext({});
    vm.runInContext(block('function changeReportDay(', 'function handleDashboardDate('),ctx);
    const range = {dateFrom:'2026-12-02',dateTo:'2026-12-04'};
    ctx.changeReportDay(range,false,'2026-11-30');
    assert.equal(range.dateFrom,'2026-11-30');
    ctx.changeReportDay(range,true,'2026-12-10');
    assert.equal(range.dateTo,'2026-12-10');
    ctx.changeReportDay(range,false,'');
    assert.equal(range.dateFrom,'2026-12-10');
    assert.equal(range.dateTo,'');
});

test('CDR CSV uses applied filters even after edits and drops paging', async () => {
    let exported;
    const voiceCdr = {teamId:'3', accountId:'7', ext:'new', applied:{
        teamId:'2',accountId:'5',query:'country=mx&ext=old&page=3&per_page=10&refresh=1'}};
    const ctx = vm.createContext({state:{voiceCdr}, URLSearchParams,
        voiceAdminView:()=>true, voiceAccountView:()=>true, showToast:assert.fail,
        downloadCsvExport:(url, name, notify)=>{assert.equal(notify, assert.fail); exported=url;}, document:{getElementById:()=>null}});
    vm.runInContext(block('function voiceReportUrl(', 'function resetVoiceAccounts(') +
                    block('async function voiceCdrExport()', '\n    }')+'\n}',ctx);
    await ctx.voiceCdrExport();
    assert.equal(exported,'/api/admin/voice/cdr?country=mx&ext=old&export=1&team_id=2&account_id=5');
});
