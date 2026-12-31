const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = name => fs.readFileSync(require.resolve('../static/js/' + name + '.js'), 'utf8');
const url = 'https://github.com/example/release/app.apk';
const remote = { version_code: 2, version_name: '1.1', download_url: url };

function setup(plugin = {}, reply = remote) {
    const events = {}, storage = new Map(), requests = [], opened = [];
    let banner = null;
    const document = {
        documentElement: {lang: 'es', classList: {add() {}}},
        addEventListener(name, handler) { events[name] = handler; },
        getElementById() { return null; },
        body: {prepend(el) { banner = el; }},
        createElement() {
            const children = {};
            return {dataset: {}, setAttribute() {}, remove() { banner = null; },
                querySelector(selector) { return children[selector] ||= {}; }};
        }
    };
    const window = {open(...args) { opened.push(args); }};
    if (plugin !== null) window.Capacitor = {Plugins: {AppShell: plugin}};
    const context = vm.createContext({window, document, URL, setTimeout,
        sessionStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v)},
        async fetch(path, options) {
            requests.push([path, options.credentials]);
            if (typeof reply === 'function') return reply();
            return {status: 200, json: async () => reply};
        }
    });
    vm.runInContext(source('labels'), context);
    vm.runInContext(source('mobile'), context);
    return {document, events, storage, requests, opened, check: window.MobileNative.checkAppUpdate,
        banner: () => banner, click: name => banner.querySelector('[data-' + name + '-update]').onclick()};
}

test('web never checks for an APK, including on DOMContentLoaded', async () => {
    const app = setup(null);
    app.events.DOMContentLoaded();
    await app.check();
    assert.equal(app.banner(), null);
    assert.equal(app.requests.length, 0);
});

test('legacy APK checks once on load, switches languages and dismisses for this version', async () => {
    const app = setup();
    app.events.DOMContentLoaded();
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(app.requests, [['/api/app/android-version', 'same-origin']]);
    assert.equal(app.banner().querySelector('strong').textContent, 'Nueva versión disponible (v1.1)');
    app.document.documentElement.lang = 'zh-CN';
    app.events.change({target: {matches: selector => selector === '.language-picker'}});
    assert.equal(app.banner().querySelector('strong').textContent, '发现新版本 (v1.1)');
    assert.equal(app.banner().querySelector('[data-download-update]').textContent, '下载更新');
    app.click('dismiss');
    assert.equal(app.storage.get('sms_apk_update_dismissed'), '2');
    await app.check();
    assert.equal(app.banner(), null);
});

test('current or newer APK does not prompt, invalid local metadata defaults to v1', async () => {
    for (const versionCode of [2, 3, 0, 'bad']) {
        const app = setup({getAppVersion: async () => ({versionCode})});
        await app.check();
        assert.equal(!!app.banner(), ![2, 3].includes(versionCode));
    }
});

test('download prefers native and falls back for missing or rejected bridge methods', async () => {
    const calls = [];
    const app = setup({openExternalUrl: async obj => calls.push(obj.url)});
    await app.check();
    await app.click('download');
    assert.deepEqual(calls, [url]);
    assert.equal(app.opened.length, 0);
    const fail = async () => { throw new Error('unavailable'); };
    for (const plugin of [{}, {openExternalUrl: fail, getAppVersion: fail}]) {
        const legacy = setup(plugin);
        await legacy.check();
        await legacy.click('download');
        assert.deepEqual(legacy.opened, [[url, '_blank', 'noopener']]);
    }
});

test('untrusted URLs and nonpositive or fractional remote versions are ignored', async () => {
    for (const download_url of ['http://github.com', 'https://github.com.evil.test', 'https://x.pagoserve.com',
        'https://bad@github.com', 'https://github.com@evil.test', 'javascript:alert(1)', 'not a url']) {
        const app = setup({}, {...remote, download_url});
        await app.check();
        assert.equal(app.banner(), null);
    }
    for (const version_code of [0, -1, 2.1, '2']) {
        const app = setup({}, {...remote, version_code});
        await app.check();
        assert.equal(app.banner(), null);
    }
});

test('failed requests, non-200 responses and broken JSON stay silent', async () => {
    for (const reply of [() => { throw new Error('offline'); }, () => ({status: 500, json: () => remote}),
        () => ({status: 200, json() { throw new Error('invalid JSON'); }})]) {
        const app = setup({}, reply);
        await app.check();
        assert.equal(app.banner(), null);
    }
});
