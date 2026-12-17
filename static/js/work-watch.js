// A heartbeat only proves connectivity. All warning decisions are made on the server.
const WorkWatch = (() => {
    let clear = () => {}, details = () => {};
    function mount(user) {
        clear();
        const bar = document.querySelector('.topbar-right');
        const worker = user.role === 'team_member';
        if (!bar || (!worker && !(user.role === 'data_agent' && !user.group_lead &&
            user.permissions.includes('agent-report')))) return;
        const t = smsText, btn = document.createElement('button'), box = document.createElement('dialog');
        const title = worker ? t('Mi turno','我的班次') : t('Avisos de actividad','行为提醒');
        btn.id='work-watch';
        btn.type='button';
        btn.className='btn btn-secondary btn-sm';
        btn.title=title;
        btn.setAttribute('aria-label',title);
        btn.setAttribute('translate','no');
        if (!worker) btn.innerHTML='<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M3 17h18l-2-3V9a7 7 0 0 0-14 0v5ZM10 21q2 2 4 0"/></svg><b hidden></b>';
        else btn.textContent=title;
        const badge=btn.querySelector('b');
        bar.prepend(btn);
        box.setAttribute('translate','no');
        box.className='watch-dialog'+(worker?'':' watch-inbox');
        box.innerHTML='<header><strong>'+title+'</strong><button class="btn btn-ghost">'+t('Cerrar','关闭')+'</button></header><section></section>';
        const area=box.querySelector('section');
        document.body.append(box);
        let timer, seq=0, disposed=false, filter='', unread=false, offset=0;
        const phase={off:t('Fuera de turno','未上班'),working:t('En turno','上班中'),break:t('En pausa','休息中')};
        const labels={idle:t('Sin actividad registrada durante 6 minutos o más','连续 6 分钟以上无业务记录'),
            logout:t('Salida voluntaria durante el turno','上班期间主动退出登录'),
            lost:t('Sin conexión durante 3 minutos o más','连接中断超过 3 分钟')};
        function action(parent,label,fn) {
            const button=document.createElement('button');
            button.type='button';
            button.className='btn btn-secondary btn-sm';
            button.textContent=label;
            button.onclick=fn;
            parent.append(button);
            return button;
        }
        function shift(status) {
            btn.textContent=phase[status];
            if (!box.open || area.dataset.phase===status) return;
            area.dataset.phase=status;
            area.innerHTML='<h3>'+phase[status]+'</h3><p>'+t(
                'En turno se verifica la conexión y la última actividad (contactos, notas, llamadas y SMS). Data Agent recibe avisos de inactividad, desconexión y salida. Cerrar la página no finaliza el turno.',
                '上班期间检测连接及最近的联系人录入、催记、拨号和短信活动。无活动、掉线和退出提醒发给管辖你的 Data Agent。关闭页面不会下班。')+'</p>';
            const set=target=>()=>{area.replaceChildren(); delete area.dataset.phase; refresh(target);};
            if (status==='off') action(area,t('Iniciar turno','上班'),set('working'));
            else {
                if (status==='working') action(area,t('Pausa','休息'),set('break'));
                else action(area,t('Reanudar','继续工作'),set('working'));
                action(area,t('Finalizar turno','下班'),set('off'));
            }
        }
        const date=ms=>new Date(ms).toLocaleString('sv-SE',{timeZone:'America/Caracas'});
        function draw(data) {
            const scroll=area.scrollTop;
            area.replaceChildren();
            const tools=document.createElement('div');
            tools.className='watch-tools';
            area.append(tools);
            action(tools,t('Todos ','全部 ')+data.total,()=>{unread=false;offset=0;refresh()}).disabled=!unread;
            action(tools,t('No leídos ','未读 ')+data.unread,()=>{unread=true;offset=0;refresh()}).disabled=unread;
            action(tools,t('Marcar leídos','全部已读'),()=>refresh('all')).disabled=!data.unread;
            for (const r of data.rows) {
                const msg=action(area,'',()=>refresh(r.eid));
                msg.className='watch-msg'+(r.seen?'':' watch-new');
                const who=document.createElement('strong'), when=document.createElement('small');
                who.textContent=r.username;
                when.textContent=date(r.issued)+' VE';
                msg.append(who,when,document.createElement('br'),labels[r.kind]);
                const sub=document.createElement('div');
                sub.textContent=(r.kind==='idle'?t('Desde ','起算 '):t('Inicio ','开始 '))+date(r.anchor)+
                    (r.recovered?t(' · Reconexión ',' · 恢复 ')+date(r.recovered):'');
                msg.append(sub);
            }
            if (!data.rows.length) area.append(t('Sin avisos','暂无消息'));
            const pages=document.createElement('div');
            pages.className='watch-tools';
            area.append(pages);
            if (offset) action(pages,'← '+t('Anterior','上一页'),()=>{offset-=30;refresh()});
            if (offset+30<(unread?data.unread:data.total)) action(pages,t('Siguiente','下一页')+' →',()=>{offset+=30;refresh()});
            area.scrollTop=scroll;
        }
        // Coordinate regular pulses only. Shift changes and recovery bypass the lease.
        async function pulse(regular, headers) {
            const key='watch-beat:'+user.id;
            const send=async()=>{
                if (disposed) return null;
                if (regular) {
                    try {
                        const last=JSON.parse(localStorage.getItem(key));
                        const age=Date.now()-last.at;
                        if (age>=0 && age<14000 && Object.hasOwn(phase,last.phase))
                            return last;
                    } catch (_) {} // storage disabled or missing
                }
                const res=await api('/api/work/pulse',{method:'POST',headers,body:{}});
                try { localStorage.setItem(key,JSON.stringify({at:Date.now(),phase:res.phase})); } catch (_) {}
                return res;
            };
            return navigator.locks && regular ? navigator.locks.request(key,send) : send();
        }
        async function refresh(value,regular=false) {
            if (disposed) return;
            clearTimeout(timer);
            const token=++seq;
            const watch='/api/work/watch?';
            const headers={'Content-Type':'application/json','X-Work-User':String(user.id)};
            const post=body=>({method:'POST',headers,body});
            try {
                if (worker) {
                    const data=value ? await api('/api/work/shift',post({phase:value})) : await pulse(regular,headers);
                    if (value) {
                        try { localStorage.removeItem('watch-beat:'+user.id); } catch (_) {}
                    }
                    if (data && token===seq) shift(data.phase);
                } else {
                    if (value) await api(watch+filter,post({eid:value}));
                    const data=await api(watch+(box.open?filter+'&offset='+offset+(unread?'&unread=1':''):'badge=1'),{headers});
                    if (token!==seq) return;
                    if (box.open) draw(data);
                    const count=filter && box.open ? (await api(watch+'badge=1',{headers})).unread : data.unread;
                    if (token!==seq) return;
                    badge.hidden=!count;
                    badge.textContent=count>99?'99+':count;
                }
                if (token===seq) btn.title=title;
            } catch(e) {
                if (token!==seq) return;
                delete area.dataset.phase;
                area.textContent=e.message;
                btn.title=e.message;
                if (worker) btn.textContent=t('Verificar turno','核对班次');
                else { badge.hidden=false; badge.textContent='!'; }
            } finally {
                if (token===seq) timer=setTimeout(()=>refresh(undefined,true),worker?15000:10000);
            }
        }
        function open(query='') {
            filter=query; unread=false; offset=0;
            box.querySelector('strong').textContent=query?t('Alertas de la cuenta','账户警告明细'):title;
            box.showModal();
            refresh();
        }
        btn.onclick=()=>open();
        box.querySelector('button').onclick=()=>box.close();
        box.onclose=()=>{filter='';area.replaceChildren();delete area.dataset.phase;refresh()};
        if (!worker) details=(mid,day,end)=>open(new URLSearchParams({member:mid,day,end}).toString());
        const wake=()=>{if (!document.hidden) refresh()};
        document.addEventListener('visibilitychange',wake);
        window.addEventListener('online',wake);
        clear=()=>{
            disposed=true; ++seq; clearTimeout(timer); details=()=>{};
            document.removeEventListener('visibilitychange',wake);
            window.removeEventListener('online',wake);
            btn.remove(); box.remove();
        };
        refresh();
    }
    return {mount,clear:()=>clear(),details:(...args)=>details(...args)};
})();
