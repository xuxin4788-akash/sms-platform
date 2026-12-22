const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');

function editor(user) {
    const ctx = vm.createContext({
        state: {user}, window: {panelText: String},
        document: {createElement: () => ({dataset:{}, isConnected:true})},
        escapeHtml: s => s.replaceAll('<','&lt;')
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/js/access.js'),'utf8'),ctx);
    return ctx;
}

test('pool management entry excludes trainers and disabled teams; admin can only pick eligible teams',async () => {
    for (const role of ['trainer','data_agent','team_admin','admin']) {
        const ctx = editor({role,permissions:['users'],training_access:false});
        const buttons = [];
        const anchor = {parentElement:{querySelector:()=>null},before:b=>buttons.push(b)};
        ctx.api = async () => ({teams:[{id:1,training_access:true},{id:2,training_access:false}]});
        await ctx.trainingPoolEntry(anchor);
        if (role!=='admin') {
            assert.equal(buttons.length,0);
            continue;
        }
        ctx.trainingAccounts = teams => teams.map(t=>t.id);
        assert.deepEqual(buttons[0].onclick(),[1]);
    }
});

test('pool selection escapes names, disables occupied accounts and retains filtered selections',()=>{
    const ctx = editor({});
    const search = {};
    const form = {
        insertAdjacentHTML(_,html) { this.html=html; },
        querySelector:()=>search,
        querySelectorAll:selector=>selector.includes('checked') ? [{value:'2'}] : []
    };
    const ids = ctx.trainingList(form,[{id:1,username:'<account>'},{id:2,username:'two'}],[2],{1:'<lead>'});
    assert.match(form.html,/value="1"\s+disabled/);
    assert.match(form.html,/value="2" checked/);
    assert.doesNotMatch(form.html,/<account>|<lead>/);
    search.oninput({target:{value:'unrelated'}});
    assert.deepEqual([...ids()],[2]);
});

test('trainer permissions submit one atomic edit and cancel removals before PUT', async () => {
    const ctx = editor({});
    const form = {
        elements:{group_lead:{checked:false},read_export:{checked:false}},
        querySelectorAll:selector => {
            assert.equal(selector,'[name=account]:checked');
            return [{value:'3'}];
        }
    };
    const data = {team:1,rights:[],pool_enabled:true,pool_ids:[2,3]};
    const calls = [];
    ctx.api = (url,options) => calls.push(JSON.parse(JSON.stringify({url,...options})));
    ctx.panelConfirm = () => false;
    assert.equal(ctx.saveTrainerPermissions(4,data,form),false);
    assert.equal(calls.length,0);
    ctx.panelConfirm = () => true;
    await ctx.saveTrainerPermissions(4,data,form);
    const personal = {team:1,previous:[],group_lead:false,read_export:false};
    assert.deepEqual(calls,[{url:'/api/access/4',method:'PUT',
        body:{...personal,pool_previous:[2,3],account_ids:[3]}}]);
    data.pool_enabled = false;
    ctx.panelConfirm = () => assert.fail('read-only pool');
    await ctx.saveTrainerPermissions(4,data,form);
    assert.deepEqual(calls[1].body,personal);
});
