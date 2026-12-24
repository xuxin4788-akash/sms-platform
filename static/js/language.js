// Keep the source string on the node, never derive it by reversing a translation.
// Dynamic views replace DOM subtrees, so translate only new/updated nodes.
(() => {
    'use strict';
    const labels = window.panelLabels;
    Object.assign(labels, {
        'El registro y los cambios requieren una foto en vivo y aprobación del administrador.':'首次录入或修改均须实时拍照并由管理员审核通过后生效。',
        'Espere a que se carguen ambas fotos.':'请等待两张照片加载完成。',
        'Usar cámara':'使用当前设备摄像头拍照','Escanear con el móvil':'用手机扫码拍照','En revisión':'审核中',
        'Verifica el ID y toma una foto.':'请核对 Binance ID 并完成拍照。','Foto de ficha':'档案原自拍照',
        'Foto de verificación':'实时核验照','Foto de verificación (VE)':'核验拍摄时间（VE）',
        'Portal del Empleado':'员工个人门户','Consulta de nómina y ficha personal':'个人档案与工资奖金查询',
        'Panel de trabajo':'工作台','Ej.: A-035':'例如 A-035','¡Bienvenido al sistema Pagoserve SMS!':'欢迎使用 Pagoserve SMS 系统！',
        'Cambia tu clave inicial (123456). Después revisa tu equipo, líder, teléfono, correo, documento y cuenta de pago. Completa los datos que faltan y solicita una corrección o contacta al administrador si hay errores.':'请先修改初始密码（123456），进入后请及时核对所属团队、组长、手机号、邮箱、身份证信息及收款账户。缺失资料请补全，信息有误请提交修改申请或联系管理员。',
        'Cambio de clave pendiente':'待改密','Sin documento ID':'缺身份证','Documento ID':'身份证信息','Sin cambiar clave':'未改密','Sin ID':'缺身份证',
        'Solo empleados a tu cargo · Hora de Venezuela':'仅显示本人名下员工 · 委内瑞拉时间',
        'La baja es inmediata. Se desvinculan las cuentas, se cambian sus contraseñas y se cierran sus sesiones.':'辞退立即生效，工作账号将自动解绑、重置密码并强制下线。',
        'Solo se podrá consultar la nómina durante 7 días. No se añade a la lista de bloqueo. Para volver, se requiere un nuevo ingreso.':'个人账号保留 7 天只读查薪权限，不加入黑名单。重新入职须另走入职流程。',
        'Indique el motivo de la baja.':'请填写辞退原因。','Confirmar baja':'确认辞退','Baja registrada.':'已辞退员工。',
        'Consulta de nómina hasta (VE)':'查薪截止时间（委内）',
        'Postulantes y origen':'候选人资料与来源','Rotación post-capacitación':'培训后人员流动',
        'Origen':'来源','Instructor':'培训员','En proceso':'处理中','Solo descartados':'仅看淘汰',
        'Descartados en capacitación':'培训淘汰','Capacitación aprobada':'培训通过人数','Tasa de aprobación':'培训通过率',
        'Conversión a contratación':'入职转化率','En activo':'在职','Bajas':'离职','Tasa de bajas':'总离职率',
        'Promedio de días':'平均在职天数','Retención a 7 días':'7 日留存率','Retención a 15 días':'15 日留存率',
        'Retención a 30 días':'30 日留存率','Agrupar por':'分组维度','Motivos de baja':'离职原因分布',
        'Baja (VE)':'离职时间（委内）','Tasa de descarte':'淘汰率','Etapa de descarte':'淘汰环节',
        'Postulación (VE)':'申请时间（委内）','Descarte (VE)':'淘汰时间（委内）','Exportar Excel':'导出 Excel',
        'Historial de revisiones':'审核记录','Mis revisiones y comentarios':'我的审核与反馈','Corrección de fechas':'更正时间',
        'Inicio de capacitación (VE)':'培训开始时间（委内）','Fecha de contratación (VE)':'入职时间（委内）',
        'Comentario o motivo (opcional al aprobar, obligatorio al devolver o descartar)':'反馈或说明（通过可选填，退回/拒绝必填）',
        'Comentario o motivo':'反馈或原因','Revisor':'审核人','Etapa actual':'当前阶段','Revisión (VE)':'审核时间（委内）',
        'Devuelto':'已退回','Devueltos':'已退回','Aprobados':'已通过','Descartados':'已拒绝',
        'Resultado':'结果','Código de capacitación':'培训号','Sin revisiones':'暂无审核记录',
        'Relevos diarios':'每日换班流水','Contraseñas nuevas':'新密码回执','Guárdalas antes de cerrar.':'仅显示一次，请在关闭前保存。',
        'Antes de las 09:30 VE · sin aprobación':'委内时间 09:30 前 · 组长免审解绑',
        'Desde las 09:30 VE · los líderes necesitan aprobación':'委内时间 09:30 起 · 组长解绑需审批',
        'Control de entrada desactivado':'未开启签到监控，不执行自动解绑',
        'Solo sin entrada':'仅看未打卡','Seleccionar sin entrada':'一键勾选未打卡','Entrada de hoy (VE)':'今日打卡（委内时间）',
        'Solicitar desvinculación en lote':'批量申请解绑','Desvincular y renovar claves en lote':'批量解绑并重置密码',
        'Aprobar en lote':'批量批准解绑','Todos los eventos':'全部事件','Asignación':'当日分号',
        'Desvinculación matutina':'早班解绑','Sin entrada a las 09:30':'09:30 未打卡自动解绑',
        'Desvinculación autorizada':'管理员解绑','Clave renovada':'已改密','Hora VE':'委内时间',
        'Evento':'事件','Operador':'操作人','Entrada':'打卡','Copiar todo':'复制全部','Seleccionar':'选择',

        'Revise la coincidencia antes de aprobar o vincular cuentas.':'审批或绑定账户前请先核查命中记录。',
        'Reclutador':'招聘 RH','Todos los reclutadores':'全部 RH',
        'Alerta de lista negra':'黑名单警报',
        'Documento de identidad':'身份证件',
        'Celular VE no válido. Use 412, 414, 416, 422, 424 o 426 y siete dígitos no todos iguales.':'委内手机号须以 412、414、416、422、424 或 426 开头，后七位数字不能全相同。',
        'Completa tu ficha personal al iniciar sesión por primera vez':'首次登录请补齐个人资料',
        'Selecciona un método de respaldo eléctrico.':'请选择备用供电方式。',
        'Reglas de bonos':'奖金规则','Meta':'目标门槛','Bonus/Fine':'员工奖惩','TL':'组长提成',
        'Aplicar':'应用','Pegar Excel':'粘贴 Excel','Meta ⇥ Bonus/Fine ⇥ TL (opcional)':'目标门槛 ⇥ 员工奖惩 ⇥ 组长提成（可选）',
        '¿Reemplazar los tramos de este bloque?':'替换此块中的全部档位？',
        'Las metas deben ser estrictamente crecientes':'门槛必须严格递增',
        'Pegue de 1 a 100 filas de 2 o 3 columnas':'请粘贴 1–100 行数据，每行 2 或 3 列',
        'Editar límites':'编辑区间边界','Usar metas':'切回阶梯表','+ Agregar tramo':'+ 新增一档',
        'Los límites no forman una escalera continua':'自定义区间无法无损转换为连续阶梯',
        'Copiar':'复制','Duplicar':'复制此块','Bono TL: 10% del bono del empleado':'组长奖金：员工奖金的 10%',
        'No se permiten dos reglas para el mismo cliente, etapa y país del empleado. Cambie el cliente, la etapa o el país del empleado.':'同甲方、同阶段、同员工国家不可保存两套规则，请修改甲方、阶段或员工国家中的至少一项',
        'Bono TL':'组长绩效提成','Bono TL (%)':'组长提成比例 (%)','Fijo por tramo':'按档固定金额','Porcentaje':'按比例',
        'Premios y puntos':'排名奖与积分','Salario de líderes':'组长薪资配置','Bono Rank':'排名奖','Editar día':'编辑当日',
        'Presente':'出勤','Libre':'休息','Falta':'旷工','Asistencia':'出勤状态','Sin premio':'无排名奖','Quitar premio':'取消排名奖',
        'Top1 · Externo':'Top1 外部第一','Top2 · Interno':'Top2 内部第一','Primer puesto':'第一名候选','ACTA':'警告信',
        'Puntos':'积分','Meta del período':'周期积分基数','Salario por puntos':'积分工资','Total líder':'组长应发合计',
        'Meta diaria':'每日积分基数','Base del período':'周期底薪','Sin configurar':'未配置','Asignaciones':'委案数',
        'Nómina y bonos':'工资与奖金','Mi detalle de salarios y bonos':'我的工资与奖金明细','Nómina por empleado':'员工工资奖金总表',
        'Ciclo':'周期类型','Semanal':'按周','Quincenal':'按半月','Período actual':'本期','Período anterior':'上期',
        'Bases diarias':'日底薪标准','Base diaria':'日底薪',
        'Exportar .xlsx':'导出 .xlsx','Neto VE':'VE 实发合计','Neto BO':'BO 实发合计',
        'Desvinculaciones pendientes':'解绑待确认','Por confirmar':'待确认',
        'Pagos sin empleado':'未匹配员工回款数','Pagos sin etapa':'未分配阶段回款数','Exempleado':'已离职',
        'Ajustes':'补贴与扣款','Ajuste':'调整类型','Motivo':'原因','Importe':'金额','Agregar ajuste':'新增调整',
        'Anular':'作废','Importar bases':'导入日底薪','Descargar plantilla':'下载模板','Recargar':'刷新页面',
        'Sistema actualizado, recargue la página':'系统已更新，请刷新页面',
        'El bono estimado se calcula sobre todo el intervalo. Consulte Nómina y bonos para ver el acumulado diario real.':'按所选区间整体判档，仅供参考，实际奖金以“工资与奖金”页按日累计为准。',
        'Por líder y país':'按组长与国家汇总',
        'Solo desvinculaciones pendientes':'仅看待确认解绑',
        'Base acumulada':'底薪累计','Bonos diarios':'日奖金累计','Adicional':'补贴','Descuento':'扣款','Neto':'实发',
        'Detalle diario':'逐日明细',
        'Desvinculación':'解绑裁定','Sin descuento · 100%':'不扣 100%','Medio día · 50%':'扣一半 50%',
        'Descuento excedente':'扣款超出','Descuento total · 0%':'扣全部 0%','Cliente · Etapa':'甲方 · 阶段',
        'Personas':'人数','Base':'底薪','Bono':'奖金','Período':'周期','Código, nombre o Binance ID':'工号、姓名或 Binance ID','Cancelado':'已取消',
        'Etapas':'阶段种类','Agregar etapa':'新增阶段','+ Agregar etapa':'+ 新增阶段','Quitar':'移除','Restaurar':'恢复',
        'Mostrar eliminadas':'查看已移除阶段','Importar clientes y etapas':'批量导入甲方与阶段',
        '2. Complete y suba la plantilla con hasta 500 clientes.':'2. 填写并上传模板，最多 500 行。',
        'Por intervalos':'按区间计算','JSON clásico':'旧版 JSON','País del empleado':'员工国家',
        'Indicador':'计算依据','Recuperación (%)':'金额催回率 (%)','Recup. cant. (%)':'个数催回率 (%)','Recup. cant.':'个数催回率',
        'Agregar regla':'新增规则','Quitar regla':'移除规则','Agregar intervalo':'新增区间','Simulación':'试算',
        'Mínimo':'下限','Máximo':'上限','Venezuela · USDT':'委内瑞拉 · USDT','Bolivia · BOB':'玻利维亚 · BOB',
        'Número inválido':'数字格式错误','Venezuela':'委内瑞拉','Bolivia':'玻利维亚','Exportar etapas':'导出阶段表','Importar etapas':'导入覆盖阶段',
        'Importar empleados':'导入老员工',
        '1. Descargar plantilla actual':'1. 下载最新模板',
        '2. Complete y suba la plantilla con hasta 500 empleados.':'2. 填写并上传模板，最多 500 名员工。',
        'Empleados importados':'已导入员工',
        'Contraseña inicial 123456. Cambio obligatorio al iniciar sesión.':'初始密码 123456，首次登录必须修改。',
        'Exportar Excel':'导出阶段表',
        'Importar Excel':'批量导入覆盖',
        'Importar':'导入',
        'Importando… Espere a que termine la operación.':'正在导入，请等待操作完成。',
        'Fila':'行',
        'No se pudo descargar el archivo.':'文件下载失败。',
        'Se reemplazará la etapa de cada cuenta incluida y se conservará el historial. Las demás cuentas no cambiarán.':
            '导入将自动覆盖文件中工作账户的当前系统阶段并保留历史记录，未列出账户不受影响。',
        'Una etapa vacía o SIN_ETAPA elimina la asignación actual. Máximo 2000 cuentas.':
            '阶段留空或填写 SIN_ETAPA 将清空当前阶段。最多 2000 个账户。'
    });
    const key = 'panel.language';
    const originals = new WeakMap();
    const controls = document.querySelectorAll('.language-picker');
    const attrs = ['placeholder','aria-label','title','data-label'];
    const observerOptions = {childList:true, subtree:true, characterData:true,
        attributes:true, attributeFilter:attrs};
    const skip = 'script,style,svg:not([data-ui]),pre,code,.reply-body,.preview-content,[translate=no],[contenteditable],#user-name,.agent-picker:not([data-columns]) div';
    const mixed = {
        'Voz (电呼)':'语音电话','Configuracion de Voz (电呼)':'语音配置',
        '分机账号（Extensiones）':'分机账号','Ver estadisticas de extensiones (话务统计)':'查看分机统计',
        '分机话务统计（Estadisticas de Extensiones）':'分机话务统计',
        'Volver a cuentas de extension (分机账号)':'返回分机账号'
    };
    const patterns = [
        [/^分机 (.+)：(\d+) 次，接通 (\d+) 次$/, 'Extensión $1 · $2 llamadas, $3 conectadas'],
        [/^统计日期：([\d-]+)（委内瑞拉时间 UTC−4，按呼叫开始时间）。Infinity 后台的「注册状态\/分机密码\/注册节点」为运营商私密字段，无法经 API 读取，此处以话单活跃度近似（今日有呼叫 = 活跃）。$/, 'Fecha: $1 (inicio de llamada en Venezuela, UTC−4). La API de Infinity no ofrece estado, contraseña ni nodo de registro. Se considera activa una extensión con llamadas hoy.'],
        [/^最近 (\d+) 分钟内无挂起呼叫，话单链路正常。$/, 'Sin llamadas pendientes en los últimos $1 minutos. Recepción de registros normal.'],
        [/^挂起呼叫（超过 (\d+) 分钟未回单）$/, 'Llamadas pendientes sin registro final durante más de $1 minutos'],
        [/^条（单次上限 (\d+)）。请缩小时间范围后重试，.*。$/, 'registros (máximo $1 por consulta). Reduzca el intervalo y vuelva a consultar para evitar diferencias con el operador.'],
        [/^(\d\d:\d\d): (\d+) envios$/, null, '$1：发送 $2 次'],
        [/^Limite diario: (\d+) SMS\/usuario$/, null, '每日限额：每人 $1 条短信'],
        [/^Costo por SMS facturado: ([\d.]+)$/, null, '每计费段单价：$1'],
        [/^Administrador \((.+)\)$/, null, '管理员（$1）'],
        [/^([+]?\d+) dias?$/, null, '$1 天'],
        [/^Hace (-?\d+)s$/, null, '$1 秒前'],
        [/^Hace (\d+)m$/, null, '$1 分钟前'],
        [/^Hace (\d+)h$/, null, '$1 小时前'],
        [/^Hace (\d+)d$/, null, '$1 天前'],
        [/^El precio se guarda al enviar cada correo real\. Los cambios solo afectan a envíos futuros, incluidos los pendientes\. Para los correos anteriores sin precio individual se conserva la tarifa de referencia de USD ([\d.]+) por correo\.$/, null, '实际发送每封邮件时保存单价。调价只影响后续发送的邮件，包括待发送邮件。未记录单独价格的历史邮件仍按每封 $1 美元的参考价计算。'],
        [/^Infinity sustituye la voz local \(USD ([\d.]+)\)\. Se conserva la telefonía anterior\. La voz sin equipo solo se suma a la plataforma\. Los importes oficiales no cambian\.$/, null, 'Infinity 替代本地语音（$1 美元），保留旧话机费用。未分配团队的语音仅计入平台试算。正式结算金额不变。'],
        [/^Archivo desde ([\d: .-]+) hasta ([\d: .-]+) \(fin excluido\)$/, null, '归档范围 $1 至 $2（不含结束时刻）'],
        [/^Detalle por empleado · (.+) · (\d+)$/, null, '员工明细 · $1 · $2 人'],
        [/^Total ([A-Z]{2})$/, null, '$1 合计'],
        [/^Simulación de mi equipo · USD ([\d.]+)$/, null, '本团队试算 · $1 美元'],
        [/^Los tres informes coinciden · (\d+) llamadas$/, null, '三份报表一致 · $1 通电话'],
        [/^Ajuste por redondeo de la plataforma · USD ([-\d.]+)$/, null, '平台舍入调整 · $1 美元'],
        [/^Cobertura parcial o sin datos · (.+)$/, null, '部分覆盖或暂无数据 · $1'],
        [/^Cobertura parcial · ([A-Z, ]+)$/, null, '部分覆盖 · $1'],
        [/^Conectadas sin tarifa por dirección · (\d+)$/, null, '通话方向未配置费率的接通次数 · $1'],
        [/^Sin tarifa · Entrantes con duración (\d+) · Dirección por revisar (\d+)$/, null, '无费率 · 有时长的呼入 $1 次 · 方向待核实 $2 次'],
        [/^(\d+) segmentos de cuenta sin tarifa SMS$/, null, '$1 段短信未配置账户费率'],
        [/^Fuera de la liquidación por falta de cuenta · (\d+) correos enviados y (\d+) llamadas conectadas$/, null, '因缺少归属账户未计入结算 · 已发送邮件 $1 封，已接通电话 $2 次'],
        [/^Incluido en el total sin asignar a cuentas individuales · (\d+) intentos SMS · (\d+) segmentos · (.+)$/, null, '已计入总额，尚未分配至个人账户 · $1 次短信提交 · $2 段 · $3'],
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
        [/^Sin países SMS autorizados · (\d+) miembros activos\. Los cambios limitan las rutas del equipo\. No asignan teléfonos automáticamente\.$/,null,'未授权短信国家 · $1 名活跃成员。更改将限制团队线路，不自动分配电话。'],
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
        [/^Infinity 归档 · 已同步至 ([\d: -]+)（委内瑞拉时间，不含该秒）。仅统计已同步部分。$/, 'Archivo Infinity · Sincronizado hasta $1 (hora de Venezuela, límite excluido). Solo se incluye la parte sincronizada.'],
        [/^Infinity 归档 · 已同步至 ([\d: -]+)（委内瑞拉时间，不含该秒）$/, 'Archivo Infinity · Sincronizado hasta $1 (hora de Venezuela, límite excluido)'],
        [/^(\d+) de (\d+) seleccionados$/, null, '已选择 $1 / $2 项'],
        [/^(\d+) registros$/,null,'$1 条记录'],
        [/^(\d+) \/ pág$/,null,'每页 $1 条'],
        [/^([\d-]+ → [\d-]+) · Cobertura de llamadas \(VE\) · (.*)$/,null,'$1 · 通话覆盖范围（委内瑞拉）· $2']
    ];
    const publicHome = document.documentElement.hasAttribute('data-public-home');
    let lang = 'es';
    try { if (!publicHome && localStorage.getItem(key)==='zh') lang='zh'; } catch {}
    function translate(text) {
        const s = text.trim();
        if (!s) return text;
        const failure = s.match(/^(HTTP \d+: )(.+)$/);
        if (failure && Object.hasOwn(labels,failure[2])) return failure[1]+translate(failure[2]);
        if (lang==='zh') {
            const country=s.match(/^Cargar extensiones para (.+)$|^Sin configuracion SMS para (.+)\.$/);
            if (country) {
                const name=country[1] || country[2];
                const label=Object.hasOwn(labels,name) ? labels[name] : name;
                return country[1] ? '上传分机 · '+label : label+'未配置短信。';
            }
            if (/^[A-Z]{2} · (USD [\d.]+\/min|Tarifa pendiente) · /.test(s)) {
                return s.split(' · ').map(part => Object.hasOwn(labels,part) ? labels[part] : part).join(' · ');
            }
        }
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
    // The role editor needs the original menu labels even after a Chinese reload.
    window.panelSourceText = el => originals.get(el?.firstChild)?.get('')?.source ?? el?.textContent;
    const statusLabels = {
        sent:['Enviado','已发送'], delivered:['Entregado','已送达'], failed:['Fallido','失败'],
        pending:['Pendiente','待处理'], suppressed:['Suprimido','已抑制'], completed:['Completada','已完成'],
        initiated:['Iniciada','已发起'], busy:['Ocupado','忙线'], canceled:['Cancelada','已取消'],
        'no-answer':['Sin respuesta','未接听'], answered:['Contestada','已接通'], ringing:['Sonando','振铃中']
    };
    function update(node, name, current) {
        if (!current) return;
        const memory = originals.get(node);
        const last = memory?.get(name);
        const source = last?.shown===current ? last.source : current;
        const shown = !name && node.parentElement.matches('[data-personnel="lead-staff"] > span, [data-lead-title]')
            ? (lang==='zh'?'我的员工':'Mi equipo')
            : !name && lang==='zh' && node.parentElement.matches('[data-lead-resign],[data-dismiss-title]') ? '辞退'
            : !name && lang==='zh' && node.parentElement.matches('[data-dismiss-reason]') ? '辞退原因'
            : !name && node.parentElement.matches('.badge-status') && Object.hasOwn(statusLabels,source)
            ? statusLabels[source][lang==='zh' ? 1 : 0] : translate(source);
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
            if (!el || el.matches('textarea,#ai-output') || !node.data.trim() || el.closest(skip)) return;
            // Never localize record values, employee names or free-form message content.
            if (el.closest('td') && !el.closest('button,td[colspan],.badge,[data-ui]')) return;
            if (el.matches('option') && (!el.hasAttribute('value') ||
                (/^\d+$/.test(el.value) && !el.closest('[data-ui]')))) return;
            update(node,'',node.data);
        } else if (node.nodeType===Node.ELEMENT_NODE && !node.closest(skip)) {
            // Textarea child nodes hold the default value. Only localize UI attributes.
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
        try { if (!publicHome) localStorage.setItem(key,lang); } catch {}
        apply();
    });
    apply();
    observer.observe(document.body,observerOptions);
})();
