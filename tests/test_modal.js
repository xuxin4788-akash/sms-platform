const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../static/js/app.js'), 'utf8');
const modalCode = source.slice(source.indexOf('const modalOverlay ='), source.indexOf('\n}', source.indexOf('function closeModal(event)')) + 2);

function modal(html) {
    const listeners = {};
    const overlay = {style: {}, addEventListener(type, fn) { listeners[type] = fn; }};
    const body = {};
    const nodes = {'modal-overlay': overlay, 'modal-body': body, 'modal-title': {}};
    const document = {
        getElementById: id => nodes[id],
        querySelector: selector => selector === '#modal-body form' && /<form\b/i.test(body.innerHTML) ? {} : null
    };
    const ctx = vm.createContext({document, clearBatch() {}, clearExtensionPanel() {}});
    vm.runInContext(modalCode, ctx);
    ctx.showModal('Test', html);
    function gesture(start, end) {
        listeners.pointerdown({target: start});
        listeners.pointerup({target: end});
        listeners.click({target: overlay});
    }
    return {ctx, overlay, body, listeners, gesture};
}

test('dragging from dialog to backdrop never dismisses a form or a viewer', () => {
    for (const html of ['<form><input></form>', '<p>Details</p>']) {
        const {gesture, body, overlay} = modal(html);
        gesture(body, overlay);
        assert.equal(overlay.style.display, 'flex');
        gesture(overlay, body);
        assert.equal(overlay.style.display, 'flex');
    }
});

test('forms survive backdrop clicks and still close via button or programmatic handlers', () => {
    const html = '<section><form><input value="draft"></form></section>';
    const {ctx, overlay, body, gesture} = modal(html);
    gesture(overlay, overlay);
    assert.equal(overlay.style.display, 'flex');
    assert.equal(body.innerHTML, html);
    ctx.hideModal(); // Both × and Cancel call this handler.
    assert.equal(overlay.style.display, 'none');
    ctx.showModal('Edit', html);
    ctx.closeModal();
    assert.equal(overlay.style.display, 'none');
});

test('a viewer closes only on a fresh backdrop gesture', () => {
    const {ctx, overlay, gesture, listeners} = modal('<p>Details</p>');
    const event = {target: overlay};
    ctx.closeModal(event);
    assert.equal(overlay.style.display, 'flex');
    listeners.pointerdown(event);
    listeners.pointercancel(event);
    ctx.closeModal(event);
    assert.equal(overlay.style.display, 'flex');
    gesture(overlay, overlay);
    assert.equal(overlay.style.display, 'none');
});

test('presses are consumed once and never carry over to another modal', () => {
    const {ctx, overlay, body, gesture, listeners} = modal('<form></form>');
    const event = {target: overlay};
    gesture(overlay, overlay);
    body.innerHTML = 'Details';
    ctx.closeModal(event);
    assert.equal(overlay.style.display, 'flex');
    listeners.pointerdown(event);
    ctx.showModal('Next', 'Details');
    ctx.closeModal(event);
    assert.equal(overlay.style.display, 'flex');
});
