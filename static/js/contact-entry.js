// Keep the original pasted page in the browser. Send only mapped contact fields.
const contactEntry = (() => {
    const aliases = {
        name: 'nombre|nombre completo|nombre del cliente|cliente|titular|name|full name|姓名|客户姓名|客户名称',
        phone: 'telefono|telefono celular|telefono del cliente|numero de telefono|celular|movil|tel|phone|mobile|whatsapp|手机号|手机号码|电话|手机|电话号码',
        app_name: 'app|app name|aplicacion|nombre de app|producto|应用|应用名称|平台',
        amount: 'monto|monto total|monto a pagar|deuda|deuda total|saldo|saldo pendiente|importe|amount|金额|欠款金额|应还金额',
        discount_amount: 'monto de descuento|descuento|discount amount|优惠金额|减免金额',
        email: 'correo|correo electronico|email|e-mail|邮箱|电子邮件',
        payment_link: 'link|link de pago|enlace de pago|url de pago|payment link|付款链接|还款链接',
        notes: 'nota|notas|observaciones|notes|备注'
    };
    const keys = Object.keys(aliases);
    const lookup = new Map(keys.flatMap(k => aliases[k].split('|').map(a => [a,k])));
    const field = value => lookup.get(value.normalize('NFD').replace(/[\u0300-\u036f]/g,'')
        .toLowerCase().replace(/[_\s]+/g,' ').replace(/[：:* ]+$/,'').trim());

    function parse(text, mode) {
        const lines = text.split(/\r\n?|\n/).filter(l => l.trim());
        if (!lines.length) throw Error('empty');
        if (text.length > 250000) throw Error('size');
        if (mode === 'auto') {
            const first = lines[0].split('\t').map(field);
            mode = first.includes('name') && first.includes('phone') ? 'header' : 'detail';
        }
        if (mode === 'detail') {
            const row = {};
            let ignored = 0;
            for (let i=0; i<lines.length; i++) {
                const line = lines[i].trim();
                const parts = line.match(/^([^:：\t]+)[:：\t]+(.*)$/);
                const key = field(parts ? parts[1] : line);
                if (!key) { ignored++; continue; }
                let value = parts ? parts[2].trim() : '';
                if (!value && i+1 < lines.length && !field(lines[i+1]) &&
                    (!/[:：\t]/.test(lines[i+1]) || /^https?:\/\//i.test(lines[i+1].trim())))
                    value = lines[++i].trim();
                if (!value) continue;
                if (row[key] && row[key] !== value) throw Error('conflict');
                row[key] = value;
            }
            if (!Object.keys(row).length) throw Error('unknown');
            return {rows:[row], ignored};
        }
        const header = mode === 'header';
        const split = line => line.split('\t').map(cell => cell.trim());
        const columns = header ? split(lines.shift()).map(field) : keys;
        const known = columns.filter(Boolean);
        if (!known.includes('name') || !known.includes('phone')) throw Error('header');
        if (known.length !== new Set(known).size) throw Error('conflict');
        if (!lines.length || lines.length > 200) throw Error('limit');
        const rows = lines.map(line => {
            const cells = split(line);
            if (cells.length > columns.length || cells.length < 2 || (header && cells.length !== columns.length))
                throw Error('columns');
            const row = {};
            cells.forEach((v,i) => { if (columns[i]) row[columns[i]]=v; });
            return row;
        });
        return {rows, ignored:columns.length-known.length};
    }

    async function open() {
        const t = smsText;
        const labels = {
            name:t('Nombre','姓名'), phone:t('Teléfono','电话'), app_name:'APP',
            amount:t('Monto','金额'), discount_amount:t('Descuento','优惠金额'),
            email:t('Correo','邮箱'), payment_link:t('Link de pago','付款链接'), notes:t('Notas','备注')
        };
        const messages = {
            size:t('Pegue menos de 250 000 caracteres.','内容过长，请分批粘贴，每次最多 25 万字符。'),
            empty:t('Pegue los datos primero.','请先粘贴资料。'),
            unknown:t('No se reconocen las etiquetas. Revise el ejemplo.','未识别到字段，请参照示例。'),
            conflict:t('Hay campos repetidos. Revise el origen.','字段冲突，请检查重复的标签或列。'),
            header:t('Incluya nombre y teléfono en los encabezados.','表头需要包含姓名和电话。'),
            limit:t('Se admiten de 1 a 200 filas.','每次支持 1 至 200 行。'),
            columns:t('Revise las columnas. Use tabulaciones y conserve las celdas vacías.','列数不符，请使用制表符分列并保留空单元格。'),
            existing:t('Ya existe','已有联系人'), duplicate:t('Repetido en la lista','本批重复')
        };
        showModal(t('Registro rápido','快速录入'), `
            <div id="quick-entry" translate="no">
              <div class="qe-controls">
                <label>${t('Origen','来源')}<select id="qe-mode">
                  <option value="auto">${t('Automático','自动识别')}</option>
                  <option value="detail">${t('Detalle de un cliente','单个客户详情')}</option>
                  <option value="header">${t('Tabla con encabezados','表格 · 含表头')}</option>
                  <option value="plain">${t('Tabla sin encabezados','表格 · 无表头')}</option>
                </select></label>
                <label>${t('Grupo para este lote','本批群组')}<select id="qe-group"><option value="">${t('Sin grupo','不分组')}</option></select></label>
                <label>${t('APP si falta','空白时使用此 APP')}<input id="qe-app" list="qe-apps" autocomplete="off" placeholder="${t('Opcional','可选')}"></label>
                <datalist id="qe-apps"></datalist>
              </div>
              <div id="qe-source">
                <p id="qe-tip"></p>
                <textarea id="qe-text" rows="7" autocomplete="off" spellcheck="false" aria-label="${t('Pegar datos','粘贴资料')}"></textarea>
              </div>
              <p id="qe-status" role="status"></p>
              <div id="qe-grid" hidden></div>
              <p>${t('No se sobrescriben contactos con el mismo teléfono y APP. No se envían mensajes.','同手机号、同 APP 的已有联系人不会被覆盖。录入不会发送消息。')}</p>
              <div class="qe-actions">
                <button class="btn btn-secondary" id="qe-back" hidden>${t('Volver al texto','返回原文')}</button>
                <button class="btn btn-secondary" id="qe-next" hidden>${t('Guardar y continuar','保存并继续')}</button>
                <button class="btn btn-primary" id="qe-check" disabled>${t('Vista previa','预览并检查')}</button>
                <button class="btn btn-primary" id="qe-save" hidden>${t('Confirmar y guardar','确认保存')}</button>
              </div>
            </div>`);
        const root = document.getElementById('quick-entry');
        const el = id => root.querySelector('#qe-'+id);
        const mode = el('mode'), source = el('text'), grid = el('grid'), status = el('status');
        let preview = false, busy = false, ignored = 0;
        function hint() {
            const detail = ['auto','detail'].includes(mode.value);
            el('tip').textContent = mode.value==='auto'
                ? t('Pegue un detalle con etiquetas o una tabla con encabezados. Para una tabla sin encabezados, cambie el origen.',
                    '粘贴带字段名的客户详情，或带表头的网页表格。无表头时请切换来源。')
                : detail ? t('Pegue una etiqueta por línea.','粘贴客户详情，每行一个字段。') :
                mode.value==='header' ? t('Copie la tabla con sus encabezados. Hasta 200 filas.','复制网页表格，保留表头，最多 200 行。') :
                t('Orden de columnas con tabulaciones: ','按以下顺序粘贴，使用制表符分列：') + Object.values(labels).join(' · ');
            source.placeholder = detail ? 'Nombre: Ana López\nTeléfono: 5512345678\nAPP: …\nMonto: 1500.00\nLink de pago: https://example.com/' :
                (mode.value==='header' ? 'Nombre\tTeléfono\tAPP\n' : '')+'Ana López\t5512345678\t…';
        }
        function buttons(ok) {
            el('check').hidden = ok;
            el('check').textContent = preview ? t('Validar cambios','重新检查') : t('Vista previa','预览并检查');
            el('save').hidden = el('next').hidden = !ok;
            el('back').hidden = !preview;
            grid.hidden = !preview;
            el('source').hidden = preview;
            mode.disabled = el('app').disabled = preview;
        }
        function reset() {
            preview = false;
            grid.replaceChildren();
            status.textContent = '';
            buttons(false);
            source.focus();
        }
        function draw(results) {
            preview = true;
            const bad = results.filter(r => r.errors.length).length;
            buttons(!bad);
            status.textContent = t(`${results.length} filas · ${bad} por corregir · ${ignored} campos omitidos`,
                `共 ${results.length} 行 · ${bad} 行需修改 · 忽略 ${ignored} 个未识别字段`);
            grid.innerHTML = '<table><thead><tr><th>#</th><th>'+t('Estado','状态')+'</th>'+
                keys.map(k=>'<th>'+labels[k]+(['name','phone'].includes(k)?' *':'')+'</th>').join('')+
                '<th></th></tr></thead><tbody></tbody></table>';
            const body = grid.querySelector('tbody');
            results.forEach(({row,errors},index) => {
                const tr = body.insertRow();
                tr.insertCell().textContent = index+1;
                tr.insertCell().textContent = errors.map(k=>messages[k] || labels[k]).join(', ') || t('Listo','可保存');
                tr.classList.toggle('qe-error',!!errors.length);
                for (const k of keys) {
                    const input = document.createElement('input');
                    input.dataset.field = k;
                    input.autocomplete = 'off';
                    input.setAttribute('aria-label',labels[k]+' '+(index+1));
                    input.value = row[k];
                    if (k==='app_name') input.setAttribute('list','qe-apps');
                    if (errors.includes(k)) input.setAttribute('aria-invalid','true');
                    tr.insertCell().append(input);
                }
                const remove = document.createElement('button');
                remove.className='btn btn-secondary btn-sm';
                remove.textContent=t('Omitir','移除');
                remove.onclick=()=>{ tr.remove(); if (!body.rows.length) reset(); else dirty(); };
                tr.insertCell().append(remove);
            });
        }
        function dirty() {
            if (!preview) return;
            grid.querySelectorAll('tr td:nth-child(2)').forEach(cell=>{ cell.textContent='—'; });
            buttons(false);
            status.textContent=t('Valide los cambios antes de guardar.','内容已修改，请重新检查后保存。');
        }
        async function submit(confirm, more=false) {
            if (busy || (confirm && (!preview || el('save').hidden))) return;
            busy = true;
            root.inert = true;
            root.dataset.saving = String(confirm);
            try {
                let rows;
                if (!preview) {
                    const parsed = parse(source.value,mode.value);
                    ignored = parsed.ignored;
                    rows = parsed.rows;
                    rows.forEach(r=>{ if (!r.app_name) r.app_name=el('app').value.trim(); });
                } else {
                    rows = Array.from(grid.querySelectorAll('tbody tr'), tr =>
                        Object.fromEntries(Array.from(tr.querySelectorAll('input'), i=>[i.dataset.field,i.value])));
                }
                status.textContent = t('Procesando…','处理中…');
                const result = await api('/api/contacts/quick',{method:'POST',body:{
                    rows, confirm, group_id:Number(el('group').value)||null
                }});
                if (!root.isConnected) return;
                if (confirm && result.created===rows.length) {
                    source.value='';
                    root.inert=false;
                    reset();
                    const message = t('Contactos guardados: ','已保存联系人数量：')+result.created;
                    if (more) status.textContent = message;
                    else {
                        root.dataset.saving='false';
                        hideModal();
                        showToast(message,'success');
                    }
                    if (state.currentPage==='contacts')
                        renderContacts(document.getElementById('page-content'));
                } else draw(result.rows);
            } catch(e) {
                status.textContent = messages[e.message] || e.message;
                buttons(false);
            } finally {
                busy=false;
                root.inert=false;
                root.dataset.saving='false';
            }
        }
        source.onkeydown = event => {
            if (event.key==='Enter' && (event.ctrlKey || event.metaKey) && !el('check').disabled) {
                event.preventDefault();
                submit(false);
            }
        };
        mode.onchange=hint;
        grid.oninput=el('group').onchange=dirty;
        el('back').onclick=reset;
        el('check').onclick=()=>submit(false);
        el('save').onclick=()=>submit(true);
        el('next').onclick=()=>submit(true,true);
        hint();
        source.focus();
        try {
            const [{groups},{apps}] = await Promise.all([api('/api/groups'),api('/api/apps')]);
            if (!root.isConnected) return;
            groups.forEach(g=>el('group').add(new Option(g.name,g.id)));
            apps.forEach(a=>el('apps').append(new Option(a,a)));
            el('check').disabled=false;
        } catch(e) { status.textContent=e.message; }
    }
    return {open,parse};
})();
