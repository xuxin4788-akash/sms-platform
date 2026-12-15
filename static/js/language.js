// Keep the source string on the node, never derive it by reversing a translation.
// Dynamic views replace DOM subtrees, so translate only new/updated nodes.
(() => {
    'use strict';
    const labels = window.panelLabels;
    const key = 'panel.language';
    const originals = new WeakMap();
    const controls = document.querySelectorAll('.language-picker');
    const attrs = ['placeholder','aria-label','title','data-label'];
    const observerOptions = {childList:true, subtree:true, characterData:true,
        attributes:true, attributeFilter:attrs};
    const skip = 'script,style,svg,textarea,pre,code,.reply-body,.preview-content,[translate=no],[contenteditable],#user-name,.agent-picker:not([data-columns]) div';
    const mixed = {
        'Voz (电呼)':'语音电话','Configuracion de Voz (电呼)':'语音配置',
        '分机账号（Extensiones）':'分机账号','Ver estadisticas de extensiones (话务统计)':'查看分机统计',
        '分机话务统计（Estadisticas de Extensiones）':'分机话务统计',
        'Volver a cuentas de extension (分机账号)':'返回分机账号'
    };
    const patterns = [
        [/^Permisos de cuenta, menú, servicios y datos · Página (\d+)$/,null,'账户、菜单、服务与数据权限 · 第 $1 页'],
        [/^¿Archivar (\d+) usuario\(s\)\? Se bloqueará el acceso y se conservarán el historial y el equipo\.$/,null,'归档 $1 个用户吗？将禁止登录并保留历史记录和团队归属。'],
        [/^Se importaran (\d+) contacto\(s\) del telefono\. Continuar\?$/,null,'将从手机导入 $1 位联系人。继续吗？'],
        [/^Esta seguro de eliminar el rol "(.+)"\?$/,null,'确定删除角色“$1”吗？'],
        [/^Enviar correo a (.+)\?$/,null,'确认向 $1 发送邮件吗？'],
        [/^Crear la configuracion (.+) para (.+)\?$/,null,'为 $2 创建 $1 配置吗？'],
        [/^Aplicar a (\d+) miembros activos\. Las rutas no autorizadas quedarán bloqueadas\.$/,null,'应用于 $1 位活跃成员吗？未授权线路将被禁用。'],
        [/^(.+) · (\d+) miembros\n(.+)\n(.+)\nSe conservan las rutas y extensiones\.$/,null,'$1 · $2 名成员\n$3\n$4\n保留线路和分机。'],
        [/^Aplicar a (\d+)$/,null,'应用于 $1 人'],
        [/^(\d+) en riesgo$/i,null,'$1 个高风险'],
        [/^(\d+) en atencion$/i,null,'$1 个需关注'],
        [/^(\d+) al dia$/i,null,'$1 个正常'],
        [/^(\d+) inactivas$/i,null,'$1 个不活跃'],
        [/^(\d+) dias\. Verde = seguimiento al dia; amarillo = alguna promesa vencida o contactos estancados; rojo = cuenta inactiva, tasa alta de vencidos o mayoria de contactos estancados\.$/,null,'$1 天。绿色表示跟进及时，黄色表示存在逾期承诺或停滞联系人，红色表示账户不活跃、逾期率高或大多数联系人停滞。'],
        [/^Total: (\d+)$/,null,'合计：$1'],
        [/^Pag (\d+) \/ (\d+) \((\d+) registros\)$/,null,'第 $1 / $2 页（$3 条记录）'],
        [/^Pagina (\d+)$/,null,'第 $1 页'],
        [/^(\d+) sin leer$/,null,'$1 条未读'],
        [/^(\d+) destinatario\(s\)$/,null,'$1 位收件人'],
        [/^(\d+) contacto\(s\) seleccionado\(s\)$/,null,'已选 $1 位联系人'],
        [/^(\d+) cuentas$/,null,'$1 个账户'],
        [/^(\d+) equipos$/,null,'$1 个团队'],
        [/^Costo por SMS \(([A-Z]{2})\)$/,null,'短信单价（$1）'],
        [/^Sin envios aceptados en ([\d-]+)$/,null,'$1 无受理记录'],
        [/^Aceptados por el operador, cada 30 min \(Venezuela \(UTC-4\)\)$/,null,'运营商每半小时受理量（委内瑞拉 UTC-4）'],
        [/^Permisos de (.+)$/,null,'$1 的权限'],
        [/^Se mantiene el país heredado · (\d+) miembros activos\. Los cambios limitan las rutas del equipo\. No asignan teléfonos automáticamente\.$/,null,'保留继承的国家 · $1 名活跃成员。更改将限制团队线路，不自动分配电话。'],
        [/^Delegación activa · (\d+) miembros activos\. Los cambios limitan las rutas del equipo\. No asignan teléfonos automáticamente\.$/,null,'授权已启用 · $1 名活跃成员。更改将限制团队线路，不自动分配电话。'],
        [/^(\d+) correos anteriores sin precio individual · Tarifa de referencia fija USD ([\d.]+)$/,null,'$1 封历史邮件无独立单价 · 固定参考单价 $2 美元'],
        [/^挂起未回单\(>(\d+)min\)$/, 'Pendientes (>$1 min)'],
        [/^(\d+) 条呼叫超过 (\d+) 分钟未收到最终话单$/, '$1 llamadas sin registro final tras $2 min'],
        [/^(\d+) 行$/, '$1 filas'],
        [/^分机 (\d+)$/, 'Extensión $1'],
        [/^([\d-]+ → [\d-]+) · Cobertura de llamadas \(VE\) · Sin cobertura confirmada$/,null,'$1 · 通话覆盖范围（委内瑞拉）· 未确认覆盖范围'],
        [/^呼叫记录（(\d+) 条）$/, 'Registro de llamadas ($1)'],
        [/^(\d+) 条 · 第 (\d+) \/ (\d+) 页$/, '$1 registros · Página $2 / $3'],
        [/^Solo agentes asignados · Infinity · ([\d: -]*) VE · 仅显示已授权且通话时归属明确的话单 ·$/, 'Solo agentes asignados · Infinity · $1 VE · Solo llamadas con asignación verificada al inicio ·', '仅限已分配员工 · Infinity · $1 VE · 仅显示通话时归属明确的话单 ·'],
        [/^Infinity 归档 · 已同步至 ([\d: -]+)（委内瑞拉时间，不含该秒）(。仅统计已同步部分。)?$/, 'Archivo Infinity · Sincronizado hasta $1 (hora de Venezuela, límite excluido)'],
        [/^(\d+) de (\d+) seleccionados$/, null, '已选择 $1 / $2 项'],
        [/^(\d+) registros$/,null,'$1 条记录'],
        [/^(\d+) \/ pág$/,null,'每页 $1 条'],
        [/^([\d-]+ → [\d-]+) · Cobertura de llamadas \(VE\) · (.*)$/,null,'$1 · 通话覆盖范围（委内瑞拉）· $2']
    ];
    let lang = 'es';
    try { if (localStorage.getItem(key)==='zh') lang='zh'; } catch {}
    function translate(text) {
        const s = text.trim();
        if (!s) return text;
        const failure = s.match(/^(HTTP \d+: )(.+)$/);
        if (failure && Object.hasOwn(labels,failure[2])) return failure[1]+translate(failure[2]);
        const base = s.replace(/ [↑↓]$/, '');
        let value;
        if (Object.hasOwn(labels,base)) {
            const chinese = /[一-龥]/.test(base);
            const target = lang==='zh' && Object.hasOwn(mixed,base) ? mixed[base] :
                chinese === (lang==='zh') ? base : labels[base];
            value = target + s.slice(base.length);
        } else {
            for (const [re,es,zh] of patterns) {
                const to = lang==='es' ? es : zh;
                if (to && re.test(s)) { value=s.replace(re,to); break; }
            }
        }
        return value ? text.replace(s,()=>value) : text;
    }
    window.panelText = translate;
    function update(node, name, current) {
        if (!current) return;
        const memory = originals.get(node);
        const last = memory?.get(name);
        const source = last?.shown===current ? last.source : current;
        const shown = translate(source);
        if (shown===current && !last) return;
        if (!memory) originals.set(node,new Map());
        originals.get(node).set(name,{source,shown});
        if (current!==shown) {
            if (name) node.setAttribute(name,shown);
            else node.data=shown;
        }
    }
    function localize(node) {
        if (node.nodeType===Node.TEXT_NODE) {
            const el=node.parentElement;
            if (!el || !node.data.trim() || el.closest(skip)) return;
            // Never localize record values, employee names or free-form message content.
            if (el.closest('td') && !el.closest('button,td[colspan],.badge,[data-ui]')) return;
            if (el.matches('option') && (!el.hasAttribute('value') ||
                (/^\d+$/.test(el.value) && !el.closest('[data-ui]') && !/^\d+ \/ pág$/.test(el.textContent)))) return;
            update(node,'',node.data);
        } else if (node.nodeType===Node.ELEMENT_NODE && !node.closest(skip)) {
            for (const name of attrs) update(node,name,node.getAttribute(name));
            if (node.matches('input[lang]')) node.lang=document.documentElement.lang;
        }
    }
    function scan(root) {
        localize(root);
        const tree=document.createTreeWalker(root,NodeFilter.SHOW_ELEMENT|NodeFilter.SHOW_TEXT);
        while (tree.nextNode()) localize(tree.currentNode);
    }
    const observer=new MutationObserver(records=>{
        for (const record of records) {
            if (record.type==='childList') {
                for (const child of record.addedNodes) if (child.isConnected) scan(child);
            } else localize(record.target);
        }
        observer.takeRecords();
    });
    function apply() {
        document.documentElement.lang=lang==='zh'?'zh-CN':'es';
        for (const picker of controls) picker.value=lang;
        scan(document.head);
        scan(document.body);
        observer.takeRecords();
    }
    for (const picker of controls) picker.addEventListener('change',()=>{
        lang=picker.value;
        try { localStorage.setItem(key,lang); } catch {}
        apply();
    });
    apply();
    observer.observe(document.body,observerOptions);
})();
