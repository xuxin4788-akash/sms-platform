const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('extension summary scopes cards and employees, resets filters and hides private fields', async () => {
    const source = ['voice-filters','voice','extensions'].map(name => fs.readFileSync(path.join(__dirname, '../static/js/pages/'+name+'.js'), 'utf8')).join('\n');
    const page = {querySelectorAll: () => []};
    const body = {};
    const state = {user: {role: 'admin'}};
    const urls = [];
    const row = {extension: '9001', team: 'AK-MX', account: 'one', total: 2, today_total: 2,
        recorded_count: 1, tasa: 50, contestadas: 1, no_contestadas: 1, duracion_total_seg: 10};
    const ctx = vm.createContext({
        state, URLSearchParams, escapeHtml: String, EXT_COUNTRIES: [], extState: {country: 'mx'},
        document: {getElementById: id => id === 'page-content' ? page : body},
        renderVoiceCdr() {}, renderVoiceCdrStats() {}, watchReport() {},
        async api(url) {
            urls.push(url);
            const rows = url.includes('account_id=') ? [row] : [row, {...row, account: 'previous'}, {...row, extension: '9002', recorded_count: 0}];
            return {rows, report_source:'archive', through_ve:'2026-12-15 12:07:08', partial:true, total: rows.length, teams: {17: 'AK-MX'}, accounts: {32: 'one'}};
        }
    });
    vm.runInContext(source.slice(source.indexOf('function voiceAdminView('),
        source.indexOf('export {')), ctx);
    vm.runInContext(source.slice(source.indexOf('function renderExtensionStats('),
        source.indexOf('function loadExtensions(')), ctx);
    const cards = () => [...body.innerHTML.matchAll(/class="stat-num"[^>]*>(\d+)/g)].map(m => Number(m[1]));
    await ctx.renderExtensionStats(page);
    assert.deepEqual(cards(), [2, 2, 1]);
    assert.match(body.innerHTML, /仅统计已同步部分/);
    assert.match(body.innerHTML, /<td>AK-MX<\/td><td>one<\/td>/);
    await ctx.changeVoiceAccount('voiceSummary', 'teamId', '17');
    await ctx.changeVoiceAccount('voiceSummary', 'accountId', '32');
    assert.match(urls.at(-1), /admin\/voice\/extension-summary\?country=mx&team_id=17&account_id=32/);
    assert.deepEqual(cards(), [1, 1, 1]);
    await ctx.changeVoiceAccount('voiceSummary', 'teamId', '');
    assert.equal(urls.at(-1), '/api/admin/voice/extension-summary?country=mx');
    await ctx.changeVoiceAccount('voiceSummary', 'teamId', '17');
    ctx.extState.country = 'co';
    await ctx.renderExtensionStats(page);
    assert.equal(urls.at(-1), '/api/admin/voice/extension-summary?country=co');
    state.user = null;
    await ctx.renderExtensionStats(page);
    assert.equal(urls.at(-1), '/api/voice/extension-summary?country=co');
    assert.doesNotMatch(body.innerHTML, /所属团队|员工账户|AK-MX/);
});

test('daily drill-down narrows to the selected snapshot owner', () => {
    const source = ['voice-filters','voice','extensions'].map(name => fs.readFileSync(path.join(__dirname, '../static/js/pages/'+name+'.js'), 'utf8')).join('\n');
    const ctx = vm.createContext({state:{voiceCdrStats:{country:'mx'}}, location:{hash:''}});
    vm.runInContext(source.slice(source.indexOf('function voiceCdrStatsDrillDown('),
        source.indexOf('async function voiceCdrStatsExport(')),ctx);
    ctx.voiceCdrStatsDrillDown('2026-12-15','700',{dataset:{team:'none',account:'unknown'}});
    assert.equal(ctx.state.voiceCdr.accountId, 'unknown');
    assert.equal(ctx.state.voiceCdr.teamId, 'none');
    assert.equal(ctx.state.voiceCdr.country, 'mx');
});

test('trainer uses scoped agent endpoints for call details and recordings', async () => {
    const read = file => fs.readFileSync(path.join(__dirname,'../static/js/pages/'+file+'.js'),'utf8');
    const filters = read('voice-filters'), voice = read('voice');
    const state = {user:{role:'trainer',group_lead:true,agent_voice:true}};
    const ctx = vm.createContext({state,URLSearchParams,api:async url=>({url})});
    vm.runInContext(filters.slice(filters.indexOf('function voiceAdminView('),filters.indexOf('export {')),ctx);
    vm.runInContext(voice.slice(voice.indexOf('function voiceCdrRecordingUrl('),
        voice.indexOf('async function voiceCdrDownloadRecord(')),ctx);
    assert.equal(ctx.voiceReportUrl('cdr',{teamId:2,accountId:7},{}),'/api/agent/voice/cdr?team_id=2&account_id=7');
    assert.equal(await ctx.voiceCdrRecordingUrl('test','mx'),'/api/agent/voice/cdr-recording?country=mx&record=test&stream=1');
    state.user = {role:'data_agent'};
    assert.equal(ctx.voiceCdrRecordingUrl('a&b','mx',true),'/api/agent/voice/cdr-recording?country=mx&record=a%26b&stream=1&download=1');
    state.user = {role:'admin'};
    assert.equal(ctx.voiceCdrRecordingUrl('a','ar'),'/api/voice/cdr-recording?country=ar&record=a&stream=1');
    state.user = {role:'hr_recruiter'};
    assert.equal(ctx.voiceAccountView(),false);
});
