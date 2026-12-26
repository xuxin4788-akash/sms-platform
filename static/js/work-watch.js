// A heartbeat only proves connectivity. All warning decisions are made on the server.
const WorkWatch = (() => {
    let clear = () => {}, details = () => {};
    function notify(user) {
        if (user.impersonation) return;
        try {
            localStorage.removeItem('watch-beat:'+user.id);
            localStorage.setItem('watch-change:'+user.id,String(Date.now()));
        } catch (_) {}
    }
    function required(user) {
        if (user.role!=='team_member' || !user.work_watch || user.work_phase==='working') return false;
        clear();
        const dialog=document.createElement('dialog'), head=document.createElement('header');
        dialog.id='shift-required';
        dialog.className='watch-dialog';
        dialog.oncancel=e=>e.preventDefault();
        const resume=user.work_phase==='lunch';
        const title=resume?smsText('Registrar regreso del almuerzo','午休结束，签到上班'):smsText('Iniciar turno','签到上班');
        head.textContent=user.username+' · '+title;
        const note=document.createElement('p'), error=document.createElement('p');
        note.textContent=smsText('Para trabajar, inicia o reanuda tu turno. Se verifica la conexión y la actividad de trabajo. Los Data Agents asignados reciben avisos.',
            '开始工作前请先签到或结束休息。上班期间会检测在线状态和业务活动，提醒仅发送给管辖你的 Data Agent。');
        const controls=document.createElement('div');
        controls.className='watch-tools';
        function button(label,fn) {
            const b=document.createElement('button');
            b.type='button'; b.textContent=label;b.className='btn btn-secondary';
            b.onclick=async()=>{
                for(const item of controls.children) item.disabled=true;
                try {await fn()} catch(e) {error.textContent=e.message}
                finally {for(const item of controls.children) item.disabled=false}
            };
            controls.append(b);
            return b;
        }
        if(user.impersonation)button(smsText('Volver a Admin','切回总管理员'),exitImpersonation);
        button(smsText('Salir','退出登录'),logout);
        const change=async phase=>{
            await api('/api/work/shift',{method:'POST',headers:{'Content-Type':'application/json','X-Work-User':String(user.id)},body:{phase}});
            notify(user);
            location.reload();
        };
        if (resume && user.lunch_deadline) {
            const limit=new Date(user.lunch_deadline).toLocaleString();
            note.textContent=smsText('Registra tu regreso antes de la hora indicada (70 min). Si te retrasas puedes volver a trabajar y se avisará a tu Data Agent. Hora local · ',
                '午休限时 70 分钟。超时仍可签到，系统会提醒管辖你的 Data Agent。本机时间截止于 ')+limit;
        }
        button(title,()=>change('working')).className='btn btn-primary';
        dialog.append(head,note,error,controls);
        document.body.append(dialog);
        const sync=e=>{
            if (e.key==='watch-change:'+user.id) location.reload();
        };
        window.addEventListener('storage',sync);
        clear=()=>{window.removeEventListener('storage',sync);dialog.remove()};
        dialog.showModal();
        return true;
    }
    function mount(user) {
        clear();
        const bar = document.querySelector('.topbar-right, .embed-head');
        const worker = user.role === 'team_member';
        if (worker && (!user.work_watch || user.watch_end<=user.server_ms)) return;
        if (!bar || (!worker && !(['data_agent','trainer'].includes(user.role) && user.work_inbox===true &&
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
        const phase={off:t('Fuera de turno','未上班'),working:t('En turno','上班中'),break:t('Almuerzo','午休中')};
        const labels={
            idle_notice:t('Recordatorio · 3 min sin actividad + 3 min de verificación. No cuenta como alerta.', '一级提醒 · 3 分钟无活动，已核实 3 分钟，不计入警告'),
            idle_warning:t('Alerta · 10 min sin actividad + 3 min de verificación. Cuenta en el informe.', '二级警告 · 10 分钟无活动，已核实 3 分钟，计入正式统计'),
            lunch_late:t('Almuerzo de más de 70 minutos','午休超过 70 分钟'),idle:t('Sin actividad registrada durante 6 minutos o más','连续 6 分钟以上无业务记录'),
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
        // The server's monitoring window ends at 18:00 Caracas, six hours after lunch opens.
        const untilLunch=user.watch_end-6*3600000-user.server_ms;
        let lunchOpen=untilLunch<=0;
        function showLunch(button) {
            button.disabled=!lunchOpen;
            button.textContent=lunchOpen ? t('Salir a almorzar · 70 min','午休签退 · 70 分钟')
                : t('Almuerzo · Disponible desde las 12:00 VE','午休 · 12:00 VE 后开放');
        }
        const lunchTimer=worker && untilLunch>0 ? setTimeout(()=>{
            lunchOpen=true;
            const button=area.querySelector('[data-lunch]');
            if(button)showLunch(button);
        },untilLunch) : null;
        function shift(status) {
            btn.textContent=phase[status];
            if (!box.open || area.dataset.phase===status) return;
            area.dataset.phase=status;
            area.innerHTML='<h3>'+phase[status]+'</h3><p>'+t(
                'En turno se verifica la conexión y la última actividad (contactos, notas, llamadas y SMS). Data Agent recibe avisos de inactividad, desconexión y salida. Control hasta las 18:00 y cierre de sesión a las 02:00 (Venezuela).',
                '上班期间检测连接及最近的联系人录入、催记、拨号和短信活动。无活动、掉线和退出提醒发给管辖你的 Data Agent。委内瑞拉时间 18:00 停止监控，次日 02:00 自动退出。')+'</p>';
            const set=target=>()=>{area.replaceChildren(); delete area.dataset.phase; refresh(target);};
            const lunch=action(area,'',set('lunch'));
            lunch.dataset.lunch='';
            showLunch(lunch);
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
                msg.dataset.kind=r.kind;
                const who=document.createElement('strong'), when=document.createElement('small');
                who.textContent=r.username;
                when.textContent=date(r.issued)+' VE';
                msg.append(who,when,document.createElement('br'),labels[r.kind]);
                const sub=document.createElement('div');
                sub.textContent=(r.kind.startsWith('idle')?t('Desde ','起算 '):t('Inicio ','开始 '))+date(r.anchor)+
                    (r.recovered?(r.kind==='lunch_late'?t(' · Regreso ',' · 返岗 '):t(' · Reconexión ',' · 恢复 '))+date(r.recovered):'');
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
        function timed(url, options) {
            if (typeof AbortController !== 'function') return api(url, options);
            const ctrl = new AbortController();
            const abort = setTimeout(() => ctrl.abort(), 10000);
            return api(url, { ...options, signal: ctrl.signal }).finally(() => clearTimeout(abort));
        }
        async function pulse(regular, headers) {
            if (user.impersonation) return {phase:user.work_phase,deadline:user.lunch_deadline};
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
                const res=await timed('/api/work/pulse',{method:'POST',headers,body:{}});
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
                        notify(user);
                        if (data.phase==='lunch') {
                            clear();
                            location.reload();
                            return;
                        }
                    }
                    if (data && token===seq) {
                        if (data.phase==='closed') {clear();return;}
                        if (data.phase!=='working') {
                            user.work_phase=data.phase;
                            user.lunch_deadline=data.deadline;
                            required(user);
                            return;
                        }
                        shift(data.phase);
                    }
                } else {
                    if (value) await api(watch+filter,post({eid:value}));
                    const data=await timed(watch+(box.open?filter+'&offset='+offset+(unread?'&unread=1':''):'badge=1'),{headers});
                    if (token!==seq) return;
                    if (box.open) draw(data);
                    const count=filter && box.open ? (await timed(watch+'badge=1',{headers})).unread : data.unread;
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
                if (!disposed && token===seq && !(worker && user.impersonation)) timer=setTimeout(()=>refresh(undefined,true),worker?15000:10000);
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
        const sync=e=>{if (worker && e.key==='watch-change:'+user.id) refresh()};
        window.addEventListener('storage',sync);
        document.addEventListener('visibilitychange',wake);
        window.addEventListener('online',wake);
        const stopTimer=worker && user.watch_end ? setTimeout(()=>clear(),user.watch_end-user.server_ms) : null;
        clear=()=>{
            clearTimeout(stopTimer);
            clearTimeout(lunchTimer);
            disposed=true; ++seq; clearTimeout(timer); details=()=>{};
            document.removeEventListener('visibilitychange',wake);
            window.removeEventListener('online',wake);
            window.removeEventListener('storage',sync);
            btn.remove(); box.remove();
        };
        refresh();
    }
    return {mount,required,clear:()=>clear(),details:(...args)=>details(...args)};
})();
