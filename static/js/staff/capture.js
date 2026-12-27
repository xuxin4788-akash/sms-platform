// No upload credentials or image bytes leave this origin.
const mobile=document.querySelector('[data-mobile-camera]');
const base='/api/staff-portal/payout-capture/';
const label=(es,zh)=>mobile?es+' / '+zh:document.documentElement.lang.startsWith('zh')?zh:es;

async function upload(url,blob,options){
    const body=new FormData();
    body.append('photo',blob,'photo.jpg');
    const res=await fetch(url,{method:'POST',body,...options});
    if(!res.ok)throw Error((await res.json().catch(()=>({}))).error||label('Error al enviar','上传失败'));
}

function camera(host,url,done,purpose,options){
    const front=purpose==='front';
    let facing=front?'environment':'user';
    let stream,disposed=false;
    function stop(){
        stream?.getTracks().forEach(track=>track.stop());
        stream=null;
    }
    const watcher=new MutationObserver(()=>{
        if(!host.isConnected)dispose();
    });
    function dispose(){
        disposed=true;
        watcher.disconnect();
        window.removeEventListener('pagehide',dispose);
        stop();
    }
    watcher.observe(document.body,{childList:true,subtree:true});
    window.addEventListener('pagehide',dispose);
    function button(text,click){
        const b=document.createElement('button');
        b.type='button';
        b.textContent=text;
        b.onclick=click;
        host.append(b);
        return b;
    }
    function error(){
        if(disposed)return;
        stop();
        host.textContent=label('Permite el acceso a la cámara y vuelve a intentarlo.','请允许使用摄像头后重试。');
        button(label('Reintentar','重试'),start);
    }
    function snapshot(source,w,h){
        const canvas=document.createElement('canvas'), scale=Math.min(1,(front?1600:1280)/Math.max(w,h));
        canvas.width=w*scale;
        canvas.height=h*scale;
        canvas.getContext('2d').drawImage(source,0,0,canvas.width,canvas.height);
        stop();
        host.replaceChildren(canvas);
        const retry=button(label('Repetir','重拍'),start);
        const send=button(label('Confirmar y enviar','确认上传'),()=>{
            retry.disabled=send.disabled=true;
            canvas.toBlob(async blob=>{
                try{
                    await upload(url,blob,options);
                    dispose();
                    if(host.isConnected)done();
                }catch(e){
                    host.textContent=e.message;
                    button(label('Repetir','重拍'),start);
                }
            },'image/jpeg',front?0.90:0.88);
        });
        send.dataset.sendPhoto='';
    }
    async function start(){
        host.replaceChildren();
        if(!navigator.mediaDevices?.getUserMedia){
            const input=document.createElement('input');
            if(!/Android|iPhone|iPad|Mobile/i.test(navigator.userAgent)||!('capture' in input))return error();
            input.type='file';
            input.accept='image/jpeg,image/png';
            input.setAttribute('capture',facing);
            input.onchange=async()=>{
                if(!input.files.length)return;
                try{
                    const img=await createImageBitmap(input.files[0]);
                    snapshot(img,img.width,img.height);
                    img.close();
                }catch{error();}
            };
            host.append(input);
            return;
        }
        const video=document.createElement('video');
        video.playsInline=video.muted=true;
        host.append(video);
        try{
            try {
                stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:facing},
                    width:{ideal:front?1600:1280},height:{ideal:front?1200:960}},audio:false});
            } catch {
                stream=await navigator.mediaDevices.getUserMedia({video:true});
            }
            if(disposed||!video.isConnected)return dispose();
            video.srcObject=stream;
            await video.play();
            if(disposed)return;
            button(label('Cambiar cámara','切换镜头'),()=>{
                stop();
                facing=facing==='user'?'environment':'user';
                start();
            }).dataset.switchCamera='';
            button(label('Tomar foto','拍照'),()=>snapshot(video,video.videoWidth,video.videoHeight)).dataset.snap='';
        }catch{error();}
    }
    start();
    return dispose;
}

if(mobile)camera(mobile,mobile.dataset.uploadUrl,()=>{
    mobile.textContent=label('Foto enviada. Vuelve al equipo para enviar la solicitud.','照片已上传，请返回电脑提交申请。');
},mobile.dataset.kind,{credentials:'omit'});

async function drawCode(host,path,isClosed){
    const {qrcode}=await import('./qrcode.js');
    if(isClosed()||!host.isConnected)return;
    const code=qrcode(0,'M');
    code.addData(new URL(path,location.origin).href);
    code.make();
    const n=code.getModuleCount(), canvas=document.createElement('canvas');
    canvas.width=canvas.height=8*(n+8);
    const ctx=canvas.getContext('2d');
    ctx.fillStyle='white';
    ctx.fillRect(0,0,canvas.width,canvas.height);
    ctx.fillStyle='black';
    for(let y=0;y<n;y++)for(let x=0;x<n;x++)if(code.isDark(y,x))ctx.fillRect(32+x*8,32+y*8,8,8);
    if(isClosed()||!host.isConnected)return;
    host.append(canvas,label('Escanea en 10 minutos. No compartas el código.','请在 10 分钟内扫码，切勿分享二维码。'));
}

export function captureSlot(purpose,title){
    return `<div data-capture="${purpose}"><strong>${title}</strong><div>
        <button type="button" data-direct>Usar cámara</button>
        <button type="button" data-scan>Escanear con el móvil</button></div>
        <div data-viewfinder aria-live="polite"></div></div>`;
}

export function mountCapture(root,api){
    const ready=new Map();
    const apply='/api/staff'+location.pathname;
    for(const area of root.querySelectorAll('[data-capture]')){
        const purpose=area.dataset.capture;
        const slot=area.querySelector('[data-viewfinder]');
        let dispose=()=>{};
        area.querySelectorAll('button').forEach(button=>button.onclick=async()=>{
            dispose();
            const host=document.createElement('div');
            slot.replaceChildren(host);
            let timer,expiry,src,stopCamera,closed=false;
            const observer=new MutationObserver(()=>{if(!host.isConnected)dispose();});
            dispose=()=>{
                closed=true;
                stopCamera?.();
                ready.delete(purpose);
                observer.disconnect();
                window.removeEventListener('pagehide',dispose);
                clearTimeout(timer);
                clearTimeout(expiry);
                if(src)URL.revokeObjectURL(src);
                host.replaceChildren();
            };
            observer.observe(document.body,{childList:true,subtree:true});
            window.addEventListener('pagehide',dispose);
            const expired=label('Enlace vencido. Vuelve a tomar la foto o escanea otro código.','链接已过期，请重新拍照或扫码。');
            area.inert=true;
            try{
                let ticket;
                if(api)ticket=await api(base+'token',{method:'POST',body:{purpose}});
                else {
                    const res=await fetch(apply+'/capture-token',{method:'POST',credentials:'omit',
                        headers:{'Content-Type':'application/json'},body:JSON.stringify({purpose})});
                    if(!res.ok)throw Error(expired);
                    ticket=await res.json();
                }
                if(closed)return;
                const path=api?base+ticket.capture_id:apply+'/capture/'+ticket.capture_id;
                const options=api?{credentials:'same-origin'}:
                    {credentials:'omit',headers:{'X-Capture-Token':ticket.viewer_token}};
                const ttl=Number(ticket.ttl_seconds)>0?Number(ticket.ttl_seconds)*1000:10*60*1000;
                expiry=setTimeout(()=>{dispose();host.textContent=expired;},ttl);
                async function done(){
                    if(closed)return;
                    try {
                        const res=await fetch(path+'/photo',options);
                        if(!res.ok)throw Error();
                        const blob=await res.blob();
                        if(closed)return;
                        const img=new Image();
                        img.onload=()=>{if(!closed&&img.isConnected)ready.set(purpose,ticket);};
                        img.onerror=()=>{host.textContent=expired;};
                        src=URL.createObjectURL(blob);
                        img.src=src;
                        host.replaceChildren(img);
                    }catch{if(!closed)host.textContent=expired;}
                }
                if(button.hasAttribute('data-direct')){
                    stopCamera=camera(host,path+'/photo',done,purpose,options);
                    return;
                }
                await drawCode(host,ticket.url,()=>closed);
                if(closed)return;
                if(!host.isConnected)return;
                async function poll(){
                    if(closed)return;
                    try{
                        const res=await fetch(path,options);
                        if(!res.ok)throw Error(expired);
                        const status=await res.json();
                        if(closed)return;
                        if(status.has_photo)done();
                        else timer=setTimeout(poll,3500);
                    }catch{if(!closed)host.textContent=expired;}
                }
                poll();
            }catch(e){if(!closed&&host.isConnected)host.textContent=e.message;}
            finally{area.inert=false;}
        });
    }
    return purpose=>ready.get(purpose);
}
