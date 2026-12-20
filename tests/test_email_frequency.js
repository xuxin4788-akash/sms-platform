const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

test('email rate settings save independently from SMTP and expose save failures', async () => {
    const source = fs.readFileSync(path.join(__dirname, '../static/js/pages/email.js'), 'utf8');
    const calls = [];
    const ctx = vm.createContext({api: async (url, options) => calls.push([url, options])});
    vm.runInContext(source.slice(source.indexOf('function emailFrequencyForm('),
        source.indexOf('async function renderEmailConfig(')), ctx);
    const html = ctx.emailFrequencyForm({max_per_24h: 3, interval_hours: 4});
    assert.match(html, /value="3" selected/);
    assert.match(html, /name="interval_hours".*value="4"/);
    assert.match(html, /SES_INBOUND_TOPICS/);
    assert.doesNotMatch(ctx.emailFrequencyForm(null), /<form/);
    const button = {}, status = {};
    const event = {preventDefault() {}, currentTarget: {
        elements: {max_per_24h: {value:'3'}, interval_hours: {value:'4'}},
        querySelector: s => s === 'button' ? button : status
    }};
    await ctx.saveEmailFrequency(event);
    assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
        ['/api/config/email/frequency', {method:'PUT',body:{max_per_24h:3,interval_hours:4}}]
    ]);
    assert.equal(button.disabled,false);
    assert.match(status.textContent,/guardada/);
    ctx.api = async () => { throw Error('save failed'); };
    await ctx.saveEmailFrequency(event);
    assert.equal(status.textContent, 'save failed');
    assert.equal(button.disabled,false);
});
