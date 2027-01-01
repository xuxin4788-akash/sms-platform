'use strict'
const {app, BrowserWindow, Menu, ipcMain, safeStorage, session, dialog} = require('electron')
const path = require('node:path')
const {settings, api} = require('./account')
const {server} = require('./policy')
const {isolated, clearProfile, partitions} = require('./windows')
const workspace = require('./workspace')

let store, shell, active, work, timer, busy = false, cleaning = false
const quit = () => { if (!cleaning) app.quit() }
const send = (type,data) => {
  if (shell && !shell.isDestroyed()) shell.webContents.send('state', type, data)
}

function open(login) {
  const previous = shell
  const win = shell = new BrowserWindow({
    width:login ? 920 : 1380, height:login ? 740 : 900,
    minWidth:login ? 540 : 1080, minHeight:login ? 660 : 560,
    backgroundColor:'#f4f7fb', show:false, title:'Pagoserve Work Browser',
    webPreferences:{...isolated, preload:path.join(__dirname,'preload.js')}
  })
  if (previous && !previous.isDestroyed()) previous.destroy()
  win.webContents.on('will-navigate', e => e.preventDefault())
  win.webContents.setWindowOpenHandler(() => ({action:'deny'}))
  win.on('close', event => {
    if (win === shell && !cleaning && active) {
      event.preventDefault()
      clearInterval(timer)
      work?.dispose()
      app.quit()
    }
  })
  win.once('ready-to-show', () => {
    if (!win.isDestroyed()) win.show()
  })
  win.loadFile(path.join(__dirname, 'config.html'))
}

function fatal() {
  dialog.showErrorBox('Pagoserve', 'No se pudo abrir o limpiar el perfil. Reinicie la aplicación.\n无法加载或清理本地资料，请重启客户端。')
  app.quit()
}

async function logout(manual) {
  if (cleaning) return
  cleaning = true
  clearInterval(timer)
  const account = active
  active = null
  const remote = manual && account ?
    api(account.origin,'logout',{},account.token).catch(() => null) : null
  if (account) account.token = null
  work?.dispose()
  work = null
  try {
    store.forget()
    await clearProfile(session,store.data.pending)
    store.cleared()
    await remote
    cleaning = false
    open(true)
  } catch { fatal() }
}

function enter(account) {
  active = account
  open(false)
  work = workspace(shell,account,send,() => logout(true))
  timer = setInterval(async () => {
    if (active !== account) return
    try {
      const result = await api(account.origin,'pulse',work.pulse.flush(),account.token)
      if (active !== account) return
      if (result.status === 401) return logout(false)
      send('online',result.status === 200 && result.data?.ok === true)
    } catch {
      if (active === account) send('online',false)
    }
  },30000)
}

async function resume() {
  const {id,origin,pending,lang} = store.data
  if (pending) {
    await clearProfile(session,pending)
    store.cleared()
  }
  if (!id) return open(true)
  let token
  try { token = await store.token() } catch { return logout(false) }
  if (!token) return logout(false)
  let result
  try { result = await api(origin,'session',null,token) } catch {}
  if (result?.status === 401 || result?.data?.revoked === true) return logout(false)
  if (result?.status !== 200) {
    const choice = await dialog.showMessageBox({
      message:'No se pudo verificar la sesión. / 无法验证会话。',
      buttons:['Reintentar / 重试','Salir / 关闭','Borrar sesión / 清除会话'], cancelId:1
    })
    if (choice.response === 0) return resume()
    if (choice.response === 2) {
      active = {origin,token}
      return logout(true)
    }
    return app.quit()
  }
  const {profile,revoked} = result.data
  if (profile?.id !== id || revoked !== false) return logout(false)
  enter({profile,origin,token,lang})
}

async function authenticate(action, fields) {
  let origin
  try { origin = server(fields.origin) } catch { return 'server' }
  if (action === 'test') {
    const result = await api(origin,'session')
    return [200,401].includes(result.status) ? 'connected' : 'network'
  }
  const change = action === 'change'
  const body = {username:fields.username, device_id:store.data.device_id, app_version:app.getVersion(),
    ...(change ? {current_password:fields.password,new_password:fields.next} : {password:fields.password})}
  const {status,data} = await api(origin,change ? 'change-password' : 'login',body)
  if (status === 429) return 'limit'
  if (status !== 200) return change ? 'passwordError' : 'denied'
  if (data.must_change_password || data.requires_password_change) return 'change'
  const {token,profile} = data
  if (!profile?.id || !/^[\w-]{43}$/.test(token)) return 'denied'
  partitions(profile.id)
  const lang = fields.lang === 'zh' ? 'zh' : 'es'
  await store.remember(origin,profile.id,token,lang)
  enter({origin,profile,token,lang})
  return 'ok'
}

ipcMain.handle('command', async (event,action,value) => {
  if (cleaning || !shell || shell.isDestroyed() || event.sender !== shell.webContents ||
      event.senderFrame !== shell.webContents.mainFrame) return
  if (action === 'init') {
    const {origin,lang} = store.data
    return {origin,lang,profile:active?.profile}
  }
  if (active) return work.command(action,value)
  if (busy || !['login','change','test'].includes(action)) return
  busy = true
  try { return await authenticate(action,value) }
  catch { return 'network' }
  finally { busy = false }
})

if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => {
    if (!shell || shell.isDestroyed()) return
    if (shell.isMinimized()) shell.restore()
    shell.focus()
  })
  app.on('window-all-closed',quit)
  app.whenReady().then(() => {
    Menu.setApplicationMenu(null)
    store = settings(path.join(app.getPath('userData'),'account.json'),safeStorage)
    return resume()
  }).catch(fatal)
}
