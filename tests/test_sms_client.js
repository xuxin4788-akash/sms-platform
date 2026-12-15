const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { test } = require('node:test');
const src = fs.readFileSync('static/js/app.js', 'utf8');
const helpers = src.slice(src.indexOf('function newClientRef('), src.indexOf('function escapeHtml('));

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
    vm.runInContext(src.slice(0, src.indexOf('const state =')), ctx);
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

test('national prefixes follow the route without changing international numbers', () => {
    const context = vm.createContext({});
    vm.runInContext(src.slice(src.indexOf('function normalizePhone('), src.indexOf('function showBatchImportModal(')), context);
    for (const [raw, code, expected] of [
        ['11 0000 0000', '+54', '+541100000000'],
        ['3111111111', '+57', '+573111111111'],
        ['912345678', '+51', '+51912345678'],
        ['5512345678', '+52', '+525512345678'],
        ['+573111111111', '+54', '+573111111111'],
        ['00573111111111', '+52', '+573111111111'],
    ]) assert.equal(context.normalizePhone(raw, code), expected);
});

test('paste and CSV import deduplicate normalized numbers without sending', () => {
    const inputs = {
        'batch-country-code': { value: '+52' },
        'batch-phones': { value: '55 1234 5678;123; +51912345678' },
        'batch-file': { files: ['name,phone\nfirst,5512345678\nsecond,5512345679'] },
    };
    const state = { sendPhones: ['+51912345678'] };
    const ctx = vm.createContext({
        document: { getElementById: id => inputs[id] }, state,
        FileReader: class { readAsText(result) { this.onload({ target: { result } }); } },
        renderPhoneTags() {}, hideModal() {}, showToast() {},
    });
    vm.runInContext(src.slice(src.indexOf('function normalizePhone('), src.indexOf('// Global guard so a SMS batch')), ctx);
    ctx.handleBatchImport();
    assert.deepEqual(state.sendPhones, ['+51912345678', '+525512345678', '+525512345679']);
});

test('Android embed and web quick send share one in-flight guard and keep recipients separate', async () => {
    const calls = [];
    const ctx = vm.createContext({
        document: { getElementById: () => ({ style: {}, value: ' hello ' }) },
        quickSendPhones: ['+51912345678'], qsRecipients: ['+525512345678'],
        smsSending: false, SMS_MAX_LEN: 160, applySmsInputRules() {},
        showSmsSendToast() {}, closeQuickSms() {},
        async submitSms(numbers, content) { calls.push([numbers, content]); return {}; },
    });
    for (const name of ['submitQuickSend', 'submitQuickSms']) {
        const start = src.indexOf('async function ' + name + '(');
        vm.runInContext(src.slice(start, src.indexOf('\n}', start) + 2), ctx);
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
