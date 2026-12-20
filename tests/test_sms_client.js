const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { test } = require('node:test');
const src = ['sms', 'records'].map(name =>
    fs.readFileSync('static/js/pages/' + name + '.js', 'utf8')).join('\n');
const helpers = src.slice(src.indexOf('function newClientRef('), src.indexOf('// SMS content rules'));

test('same task survives network errors, refresh, partial success and pending responses', async () => {
    const saved = new Map();
    const state = { user: { id: 1 } };
    const phones = ['123', '456'];
    let response;
    const refs = [];
    function page() {
        const context = vm.createContext({
            state,
            sessionStorage: {
                getItem: key => saved.get(key),
                setItem: (key, value) => saved.set(key, value),
                removeItem: key => saved.delete(key),
            },
            async reviewSms(numbers){return {numbers,ids:[],review:'fixture'};},
            async api(url, { body }) {
                assert.equal(url, '/api/sms/send');
                refs.push(body.client_ref);
                if (!response) throw new Error('timeout');
                return response;
            },
        });
        vm.runInContext(helpers, context);
        return context;
    }
    saved.set(page().smsPayloadKey(phones, 'hola', true), 'pre-upgrade');
    await assert.rejects(page().submitSms(phones, 'hola'), /timeout/);
    assert.equal(refs[0], 'pre-upgrade');
    const ui = page();
    assert.equal(ui.smsQuotaDelta(phones, 'hola'), 0);
    assert.equal(ui.smsQuotaDelta(phones, 'otro'), 2);
    for (response of [
        { records: [{ status: 'sent' }, { status: 'failed' }] },
        { records: [{ status: 'verifying' }] },
        { idempotent: true, verifying: true },
        { idempotent: true },
    ]) await ui.submitSms([...phones].reverse(), 'hola');
    assert.equal(new Set(refs).size, 1);
    assert.equal(ui.smsQuotaDelta(phones, 'hola'), 2);
    response = { records: [{ status: 'sent' }] };
    await ui.submitSms(phones, 'hola');
    await ui.submitSms(phones, 'hola');
    assert.equal(new Set(refs).size, 3);
    const ref = ui.getSmsClientRef(phones, 'hola');
    state.user.id++;
    assert.notEqual(ui.getSmsClientRef(phones, 'hola'), ref);
});

test('date filters use Caracas midnight and preserve manual ranges', () => {
    let instant = '2026-12-15T03:59:59Z';
    class Clock extends Date {
        constructor() { super(instant); }
        static now() { return Date.parse(instant); }
    }
    const ctx = vm.createContext({ Date: Clock });
    const format = fs.readFileSync('static/js/core/format.js','utf8');
    vm.runInContext(format.replace(/^export /gm, ''), ctx);
    const auto = ctx.withToday();
    const manual = ctx.withToday();
    const cdr = ctx.withToday({}, true);
    assert.equal(auto.dateFrom, '2026-12-14');
    assert.equal(auto.dateTo, '2026-12-14');
    assert.equal(cdr.dateFrom, '2026-12-14 00:00:00');
    assert.equal(cdr.dateTo, '2026-12-14 23:59:59');
    manual.dateFrom = '2026-12-01';
    instant = '2026-12-15T04:00:00Z';
    assert.equal(auto.dateFrom, '2026-12-15');
    assert.equal(auto.dateTo, '2026-12-15');
    assert.equal(manual.dateFrom, '2026-12-01');
    assert.equal(manual.dateTo, '2026-12-14');
    assert.equal(cdr.dateTo, '2026-12-15 23:59:59');
});

test('CSV selects one phone column, preserves duplicate and malformed rows for review', () => {
    const c=vm.createContext({});
    vm.runInContext(src.slice(src.indexOf('function smsCsvPhones('),src.indexOf('async function handleBatchImport(')),c);
    assert.deepEqual([...c.smsCsvPhones('name,teléfono\r\n"a,b",5512345678\r\nb,5512345678\nc,')],['5512345678','5512345678','']);
    assert.deepEqual([...c.smsCsvPhones('5512345678\n+51912345678')],['5512345678','+51912345678']);
    for (const input of ['phone,tel\n1,2','id,name\n1,a','phone\n"open']) assert.throws(()=>c.smsCsvPhones(input));
});

test('pasting preserves national spaces and explicit prefixes', () => {
    const input={value:'+52 55 1234 5678;0445512345678'};
    const c=vm.createContext({document:{getElementById:()=>input},state:{sendPhones:[]},renderPhoneTags(){},refreshSmsQuotaUI(){}});
    vm.runInContext(src.slice(src.indexOf('function commitPhoneInput('),src.indexOf('function renderPhoneTags(')),c);
    c.commitPhoneInput();
    assert.deepEqual(c.state.sendPhones,['+52 55 1234 5678','0445512345678']);
});

test('Android embed and web quick send share one in-flight guard and keep recipients separate', async () => {
    const calls = [];
    const ctx = vm.createContext({
        document: { getElementById: () => ({ style: {}, value: ' hello ' }) },
        quickIds:new Map(), qsIds:new Map(), quickSendPhones: ['+51912345678'], qsRecipients: ['+525512345678'],
        smsSending: false, SMS_MAX_LEN: 160, applySmsInputRules() {},
        showSmsSendToast() {}, closeQuickSms() {},
        async submitSms(numbers, content) { calls.push([numbers, content]); return {}; },
    });
    for (const name of ['submitQuickSend', 'submitQuickSms']) {
        const start = src.indexOf('async function ' + name + '(');
        vm.runInContext(src.slice(start, src.indexOf('\n    }', start) + 6), ctx);
    }
    await Promise.all([ctx.submitQuickSend(), ctx.submitQuickSms()]);
    await Promise.all([ctx.submitQuickSms(), ctx.submitQuickSend()]);
    assert.deepEqual(calls, [[['+51912345678'], 'hello'], [['+525512345678'], 'hello']]);
    assert.equal(ctx.smsSending, false);
});

test('SMS cursors apply only on adjacent pages and never leak into CSV filters', async () => {
    const sent = [];
    const ctx = vm.createContext({
        URLSearchParams,
        async api(path) {
            const q = new URL(path, 'http://local').searchParams;
            sent.push(q.get('sms_cursor'));
            return {records:[{id:9,retry_index:2},{id:8,retry_index:0}]};
        },
    });
    vm.runInContext(src.slice(src.indexOf('async function smsRecordPage('), src.indexOf('async function renderRecords(')), ctx);
    const view = {};
    for (const [page,team] of [[1,2],[2,2],[1,2],[2,17],[5,17]]) {
        const filters = new URLSearchParams({page,team});
        await ctx.smsRecordPage(filters,view,{isConnected:true});
        assert.equal(filters.has('sms_cursor'),false);
    }
    assert.deepEqual(sent, [null,'after:8:0','before:9:2',null,null]);
});
