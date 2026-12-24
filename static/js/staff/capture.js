// No upload credentials or image bytes leave this origin.
const mobile=document.querySelector('[data-mobile-camera]');
const base='/api/staff-portal/payout-capture/';
const label=(es,zh)=>mobile?es+' / '+zh:document.documentElement.lang.startsWith('zh')?zh:es;

async function upload(url,blob){
    const body=new FormData();
    body.append('photo',blob,'photo.jpg');
    const res=await fetch(url,{method:'POST',body,credentials:mobile?'omit':'same-origin'});
    if(!res.ok)throw Error((await res.json().catch(()=>({}))).error||label('Error al enviar','上传失败'));
}

function camera(host,url,done){
    let stream;
    function stop(){
        stream?.getTracks().forEach(track=>track.stop());
        stream=null;
    }
    const watcher=new MutationObserver(()=>{
        if(!host.isConnected)dispose();
    });
    function dispose(){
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
        stop();
        host.textContent=label('Permite el acceso a la cámara y vuelve a intentarlo.','请允许使用摄像头后重试。');
        button(label('Reintentar','重试'),start);
    }
    function snapshot(source,w,h){
        const canvas=document.createElement('canvas'), scale=Math.min(1,1280/Math.max(w,h));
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
                    await upload(url,blob);
                    dispose();
                    if(host.isConnected)done();
                }catch(e){
                    host.textContent=e.message;
                    button(label('Repetir','重拍'),start);
                }
            },'image/jpeg',0.88);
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
            input.setAttribute('capture','user');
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
            stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:'user'},audio:false});
            if(!video.isConnected)return dispose();
            video.srcObject=stream;
            await video.play();
            button(label('Tomar foto','拍照'),()=>snapshot(video,video.videoWidth,video.videoHeight)).dataset.snap='';
        }catch{error();}
    }
    start();
}

if(mobile)camera(mobile,'/api/staff'+location.pathname,()=>{
    mobile.textContent=label('Foto enviada. Vuelve al equipo para enviar la solicitud.','照片已上传，请返回电脑提交申请。');
});

async function drawCode(host,path){
    const {qrcode}=await import('./qrcode.js');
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
    host.append(canvas,label('Escanea en 10 minutos. No compartas el código.','请在 10 分钟内扫码，切勿分享二维码。'));
}

export function mountCapture(root,api){
    const area=root.querySelector('[data-capture]');
    if(!area)return ()=>null;
    let ready=null;
    const slot=area.querySelector('[data-viewfinder]');
    area.querySelectorAll('button').forEach(button=>button.onclick=async()=>{
        ready=null;
        const host=document.createElement('div');
        slot.replaceChildren(host);
        area.inert=true;
        try{
            const ticket=await api(base+'token',{method:'POST',body:{}});
            if(!host.isConnected)return;
            const path=base+ticket.capture_id;
            function done(){
                const img=new Image();
                img.onload=()=>{if(img.isConnected)ready=ticket.capture_id;};
                img.onerror=()=>{host.textContent=label('Repita la foto','请重新拍照');};
                img.src=path+'/photo';
                host.replaceChildren(img);
            }
            if(!button.hasAttribute('data-scan'))return camera(host,path+'/photo',done);
            await drawCode(host,ticket.url);
            async function poll(){
                if(!host.isConnected)return;
                try{
                    const status=await api(path);
                    if(!host.isConnected)return;
                    if(status.has_photo)done();
                    else setTimeout(poll,2000);
                }catch(e){host.textContent=e.message;}
            }
            poll();
        }catch(e){host.textContent=e.message;}
        finally{area.inert=false;}
    });
    return ()=>ready;
}
