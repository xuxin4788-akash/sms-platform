const test=require('node:test'), assert=require('node:assert/strict');
const source=require('node:fs').readFileSync(__dirname+'/../static/js/staff/queue.js','utf8');
const tools=import('data:text/javascript;base64,'+Buffer.from(source).toString('base64'));
test('review previews use four FIFO slots and abandon the backlog when detached',async()=>{
    const {previewQueue}=await tools;
    const controller=new AbortController(),schedule=previewQueue(controller.signal);
    const started=[],release=[];
    const jobs=Array.from({length:12},(_,i)=>schedule(()=>new Promise(resolve=>{
        started.push(i);
        release.push(resolve);
        controller.signal.addEventListener('abort',()=>resolve(),{once:true});
    })));
    await new Promise(setImmediate);
    assert.deepEqual(started,[0,1,2,3]);
    release[2]();
    await new Promise(setImmediate);
    assert.deepEqual(started,[0,1,2,3,4]);
    controller.abort();
    await Promise.all(jobs);
    await schedule(()=>started.push(42));
    assert.equal(started.length,5);
});
