// The server owns the shift clock. Browser activity never resets it.
const WorkWatch = (() => {
    let close = () => {};
    function mount(user) {
        close();
        if (!user || !document.querySelector(".topbar-right")) return;
        const worker = user.role === 'team_member';
        const allowed = user.role === 'admin' || ((user.role === 'team_admin' || user.group_lead)
            && user.permissions?.includes('agent-report'));
        if (!worker && !allowed) return;
        const t = smsText;
        const text = {
            working:t('En turno','上班中'), break:t('En pausa','休息中'), off:t('Fuera de turno','未上班'),
            contact:t('Contacto nuevo','录入联系人'), note:t('Seguimiento','添加催记'),
            talking:t('En llamada','通话中'), dial:t('Marcación','拨号'), infinity:t('Llamada Infinity','Infinity 通话'),
            sms:t('Envío SMS','发送短信'), resume:t('Reanudación','继续工作')
        };
        const trigger = document.createElement('button');
        trigger.className = 'btn btn-secondary btn-sm';
        trigger.id = 'work-watch';
        trigger.textContent = worker ? t('Mi turno','我的班次') : t('Actividad en vivo','行为监控');
        document.querySelector('.topbar-right').prepend(trigger);
        const dialog = document.createElement('dialog');
        dialog.className = 'watch-dialog';
        dialog.setAttribute('translate','no');
        document.body.append(dialog);
        const title = trigger.textContent;
        dialog.innerHTML = '<header><strong>'+title+'</strong><button class="btn btn-ghost" type="button">'+
            t('Cerrar','关闭')+'</button></header><section></section>';
        const area = dialog.querySelector('section');
        const sounds = window.speechSynthesis;
        let timer, generation = 0, audio = false, announced = new Set();
        function stop() {
            ++generation;
            clearTimeout(timer);
            if (audio) sounds.cancel();
            audio = false;
            announced.clear();
            area.replaceChildren();
        }
        dialog.onclose = stop;
        dialog.querySelector('button').onclick = () => dialog.close();
        close = () => { stop(); dialog.remove(); trigger.remove(); };
        function speak(message) {
            const speech = new SpeechSynthesisUtterance(message);
            speech.lang = t('es-MX','zh-CN');
            speech.onerror = e => {
                if (audio && e.error !== 'canceled' && e.error !== 'interrupted')
                    showToast(t('Audio no disponible','语音不可用，请查看面板'),'error');
            };
            sounds.speak(speech);
        }
        async function shift(phase) {
            const token = ++generation;
            area.textContent = t('Cargando…','加载中…');
            try {
                const data = await api('/api/work/shift',phase ? {method:'POST',body:{phase}} : {});
                if (token !== generation) return;
                trigger.textContent = text[data.phase];
                area.innerHTML = '<h3>'+trigger.textContent+'</h3><p>'+t(
                    'Durante el turno se muestran altas de contactos, notas de seguimiento, llamadas y SMS. Tras 3 minutos sin actividad registrada se avisa a los responsables. Inicie una pausa o finalice el turno al salir.',
                    '上班后记录新增联系人、跟进备注、拨号及短信的最近活动时间。连续 3 分钟无记录时提醒组长和管理员。离开前请休息或下班，关闭页面不会下班。')+'</p>';
                const choices = data.phase === 'off' ? [['working',t('Iniciar turno','上班')]] :
                    [data.phase === 'working' ? ['break',t('Pausa','休息')] : ['working',t('Reanudar','继续工作')],
                     ['off',t('Finalizar turno','下班')]];
                for (const [key,label] of choices) {
                    const button = document.createElement('button');
                    button.className = 'btn btn-primary';
                    button.textContent = label;
                    button.onclick = () => shift(key);
                    area.append(button);
                }
            } catch (e) { if (token === generation) area.textContent = e.message; }
        }
        function board() {
            const token = ++generation;
            area.innerHTML = '<div class="watch-tools"><b role="status"></b><button class="btn btn-secondary btn-sm"></button></div><p>'+
                t('Aviso a los 3 min sin registro. Las llamadas externas pueden llegar tarde. Verifique antes de valorar la actividad. Actualización cada 10 s con este panel abierto.',
                '连续 3 分钟无业务记录时提醒。外部话机记录可能延迟，请核实后再判断。面板打开时每 10 秒更新。')+
                '</p><div class="watch-list"><table><thead><tr>'+
                [t('Cuenta','账户'),t('Equipo','团队'),t('Estado','状态'),t('Último evento','最近行为'),
                 t('Hora VE','委内瑞拉时间'),t('Sin registro','无记录时长')].map(x=>'<th>'+x+'</th>').join('')+
                '</tr></thead><tbody></tbody></table></div>';
            const body = area.querySelector('tbody'), summary = area.querySelector('b');
            const button = area.querySelector('button');
            button.disabled = !sounds || !window.SpeechSynthesisUtterance;
            button.textContent = button.disabled ? t('Sin voz','不支持语音') : t('Activar voz','开启语音播报');
            button.onclick = () => {
                audio = !audio;
                button.textContent = audio ? t('Silenciar','关闭播报') : t('Activar voz','开启语音播报');
                if (audio) speak(t('Voz activada','已开启语音播报'));
                else sounds.cancel();
            };
            async function poll() {
                if (token !== generation || !dialog.open) return;
                try {
                    const {rows} = await api('/api/work/watch');
                    if (token !== generation || !dialog.open) return;
                    const next = new Set(), alerts = [];
                    let working = 0;
                    body.replaceChildren();
                    for (const row of rows) {
                        const tr = body.insertRow();
                        const active = row.phase === 'working';
                        if (active) ++working;
                        let status = text[row.phase];
                        if (row.alert) {
                            const key = row.id + '/' + row.last_ms;
                            next.add(key);
                            if (audio && !announced.has(key)) alerts.push(row.username);
                            status = row.pending_phone ? t('Verificar llamada','预警 · 话机待核实') : t('Alerta','预警');
                            tr.className = 'watch-alert';
                        }
                        const idle = Math.floor(row.idle/60)+':'+String(row.idle%60).padStart(2,'0');
                        const moment = active ? new Date(row.last_ms).toLocaleTimeString('en-GB',{timeZone:'America/Caracas'}) : '—';
                        const kind = row.kind === 'working' ? t('Inicio','上班') : text[row.kind];
                        for (const value of [row.username,row.team_name,status,active ? kind : '—',moment,active ? idle : '—'])
                            tr.insertCell().textContent = value;
                    }
                    summary.textContent = working+t(' en turno · ',' 人上班 · ')+next.size+t(' alertas',' 人预警');
                    if (alerts.length) speak(alerts.slice(0,5).join(', ')+(alerts.length>5 ? t(' y otros',' 等人') : '')+
                        t('. Sin registro por tres minutos o más. Verifique las llamadas.','，三分钟以上无业务记录，请核实通话。'));
                    if (audio) announced = next;
                } catch (e) {
                    if (token !== generation) return;
                    body.replaceChildren();
                    summary.textContent = e.message;
                    if (audio) sounds.cancel();
                    if ([401,403].includes(e.status)) return;
                }
                timer = setTimeout(poll,10000);
            }
            poll();
        }
        trigger.onclick = () => {
            dialog.showModal();
            if (worker) shift(); else board();
        };
    }
    return {mount, clear:()=>close()};
})();
