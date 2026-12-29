// One FIFO per review pane. Keep a slot until the response body has been read.
export function previewQueue(signal){
    let active=0;
    const waiting=[];
    function pump(){
        while(!signal.aborted&&active<4&&waiting.length){
            const {load,resolve,reject}=waiting.shift();
            active++;
            Promise.resolve().then(()=>signal.aborted?undefined:load()).then(resolve,reject)
                .finally(()=>{active--;pump();});
        }
    }
    signal.addEventListener('abort',()=>{
        for(const task of waiting.splice(0))task.resolve();
    },{once:true});
    return load=>signal.aborted?Promise.resolve():new Promise((resolve,reject)=>{
        waiting.push({load,resolve,reject});
        pump();
    });
}
