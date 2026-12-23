const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const source=require('node:fs').readFileSync(__dirname+'/../static/js/app.js','utf8');

test('failed page import offers reload without revoking access',async()=>{
    let message,button,reloaded=false;
    const view={isConnected:true,replaceChildren(...args){[message,button]=args;}};
    const ctx=vm.createContext({
        document:{createElement:()=>({})},location:{reload(){reloaded=true;}},
        state:{user:{id:3},currentPage:'payroll'},smsText:es=>es,loadingHtml:()=>'',
        loadedPages:new Map(), loadPage:async()=>{throw Error('module unavailable');}
    });
    vm.runInContext(source.slice(source.indexOf('function renderReload('),source.indexOf('function renderAccessDenied('))+
        source.slice(source.indexOf('async function pageAction('),source.indexOf('function voiceCdrPlayRecord(')),ctx);
    await ctx.pageAction('payroll','mount',[],view);
    assert.equal(message,'Sistema actualizado, recargue la página');
    button.onclick();
    assert.equal(reloaded,true);
});
