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
