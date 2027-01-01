'use strict'
const $ = id => document.getElementById(id)
const command = window.browser.command
const labels = {
  login:['Iniciar sesión','员工登录'], account:['Número de empleado o usuario','员工工号或账号'],
  password:['Contraseña personal','个人密码'], change:['Cambiar contraseña','首次登录，请修改密码'],
  next:['Nueva contraseña','新密码'], rules:['8–128 caracteres. Combine al menos dos tipos: letras, números y símbolos.','8–128 位，字母、数字和符号至少使用两种。'],
  cancel:['Volver','返回'], enter:['Entrar','登录'], save:['Cambiar y entrar','修改并登录'],
  test:['Probar conexión','测试连接'], connected:['Servidor disponible','服务器连接正常'],
  network:['No se pudo conectar. Revise el servidor.','无法连接，请检查服务器地址。'],
  denied:['Compruebe sus credenciales y el acceso.','请检查账号、密码及访问权限。'],
  passwordError:['Revise la contraseña actual y el formato de la nueva.','请检查原密码和新密码格式。'],
  limit:['Demasiados intentos. Intente más tarde.','尝试次数过多，请稍后重试。'],
  server:['Use HTTPS o HTTP local sin ruta.','仅支持 HTTPS 或本机 HTTP，请勿包含路径。'],
  privacy:['Se registran tiempos de actividad y rutas de trabajo anonimizadas. No se guardan teclas ni se supervisa WhatsApp.','工作区统计活跃时长及脱敏访问路径，不记录按键内容，不监控 WhatsApp。'],
  slot:['Cuenta','工作账号'], logout:['Cerrar sesión','退出登录'], add:['Nueva pestaña','新建标签'],
  back:['Atrás','后退'], forward:['Adelante','前进'], reload:['Actualizar','刷新'], close:['Cerrar pestaña','关闭标签'],
  split:['Entrada lateral','并列录入'], float:['Ventana fija','置顶小窗'], width:['Ancho lateral','侧栏宽度'],
  address:['Dirección web','网址'], url:['Dirección no válida','网址无效'],
  whatsapp:['Use el botón WhatsApp de la barra superior.','请点击顶栏专用 WhatsApp 按钮打开']
}
let lang, changing = false, current, warning
const t = key => labels[key][lang === 'zh' ? 1 : 0]

function translate() {
  document.documentElement.lang = lang
  $('language').textContent = lang === 'zh' ? 'Español' : '中文'
  for (const el of document.querySelectorAll('[data-label]')) el.textContent = t(el.dataset.label)
  for (const el of document.querySelectorAll('[data-tip]')) {
    el.title = t(el.dataset.tip)
    el.setAttribute('aria-label',el.title)
  }
  for (const el of document.querySelectorAll('[data-slot]')) el.textContent = t('slot') + ' ' + el.dataset.slot
  $('heading').textContent = t(changing ? 'change' : 'login')
  $('submit').textContent = t(changing ? 'save' : 'enter')
  $('message').textContent = ''
}

function changeMode(value) {
  changing = value
  $('newField').hidden = $('cancel').hidden = !value
  $('next').required = value
  $('user').readOnly = $('origin').readOnly = value
  $('next').value = ''
  translate()
  if (value) $('next').focus()
}

async function submit(test) {
  const form = $('auth')
  const fields = {origin:$('origin').value,lang}
  if (!test) Object.assign(fields,{username:$('user').value,password:$('password').value,next:$('next').value})
  for (const el of form.elements) el.disabled = true
  const result = await command(test ? 'test' : changing ? 'change' : 'login',fields).catch(() => 'network')
  for (const el of form.elements) el.disabled = false
  if (result === 'change') return changeMode(true)
  if (result && result !== 'ok') {
    $('message').textContent = t(result)
    $('message').className = result === 'connected' ? 'ok' : ''
  }
}
$('auth').onsubmit = e => { e.preventDefault(); submit(false) }
$('test').onclick = () => submit(true)
$('cancel').onclick = () => changeMode(false)
$('language').onclick = () => { lang = lang === 'es' ? 'zh' : 'es'; translate() }

function render(state) {
  const list = $('tabs')
  const selected = state.id !== current
  current = state.id
  if (selected || document.activeElement !== $('address')) $('address').value = state.url
  for (const b of document.querySelectorAll('[data-slot]')) b.setAttribute('aria-pressed', +b.dataset.slot === state.slot)
  for (const action of ['back','forward']) document.querySelector('[data-act=' + action + ']').disabled = !state[action]
  document.querySelector('[data-act=split]').setAttribute('aria-pressed',state.sidebar)
  $('width').hidden = !state.sidebar
  $('width').value = state.width
  list.replaceChildren(...state.tabs.map(tab => {
    const box = document.createElement('div')
    box.className = 'tab' + (tab.slot === 2 ? ' second' : '') + (tab.id === current ? ' active' : '')
    for (const action of ['select','close']) {
      const b = document.createElement('button')
      b.textContent = action === 'close' ? '×' : tab.title
      b.title = action === 'close' ? t('close') : t('slot') + ' ' + tab.slot + ' · ' + tab.title
      b.onclick = () => command(action,tab.id)
      box.append(b)
    }
    return box
  }))
  if (selected) list.querySelector('.active')?.scrollIntoView({inline:'nearest'})
}

for (const b of document.querySelectorAll('[data-act]')) b.onclick = () => command(b.dataset.act)
for (const b of document.querySelectorAll('[data-slot]')) b.onclick = () => command('slot', +b.dataset.slot)
$('width').oninput = () => command('width', +$('width').value)
$('address').onfocus = e => e.target.select()
$('address').onkeydown = e => {
  if (e.key === 'Enter') {
    $('address').blur()
    command('go',$('address').value)
  }
}

window.browser.listen((type,data) => {
  if (type === 'tabs') render(data)
  if (type === 'online') $('badge').classList.toggle('offline',!data)
  if (type === 'warning') {
    clearTimeout(warning)
    $('notice').textContent = t(data)
    $('notice').hidden = false
    warning = setTimeout(() => { $('notice').hidden = true },4000)
  }
})
command('init').then(state => {
  lang = state.lang
  translate()
  if (state.profile) {
    $('badge').textContent = state.profile.number + ' · ' + state.profile.full_name
    $('bar').hidden = false
    command('sync')
  } else {
    $('origin').value = state.origin
    $('login').hidden = false
    $('user').focus()
  }
})
