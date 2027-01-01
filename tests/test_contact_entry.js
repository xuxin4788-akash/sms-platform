const test = require('node:test');
const assert = require('node:assert/strict');
const {parse} = require('node:vm').runInNewContext(
    require('node:fs').readFileSync('static/js/contact-entry.js','utf8')+'\ncontactEntry');

test('automatic entry accepts labelled details, including tab-separated labels',()=>{
    assert.equal(parse('Nombre\tAna\nTeléfono\t5512345678','auto').rows[0].name,'Ana');
    assert.throws(()=>parse('电话：123\n电话：456','auto'),/conflict/);
});
test('automatic tables with and without headers preserve empty cells',()=>{
    assert.equal(parse('电话\t姓名\n123\tAna','auto').rows[0].phone,'123');
    const {rows}=parse('Ana\t+52 5512345678\t\t10\nBo\t123','auto');
    assert.equal(rows.length,2);
    assert.equal(rows[0].amount,'10');
    assert.equal(rows[0].app_name,'');
    assert.throws(()=>parse('Ana\t123\nBo','auto'),/columns/);
});
