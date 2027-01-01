'use strict'
const {BrowserWindow, WebContentsView, session} = require('electron')
const path = require('node:path')
const Pulse = require('./pulse')
const {web, whatsapp} = require('./policy')
const {isolated, partitions, navigation, configureWork, whatsAppWindow} = require('./windows')

const header = 104
const close = win => { if (win && !win.isDestroyed()) win.destroy() }

function watermark(parent, name) {
  const layer = new BrowserWindow({parent, show:false, transparent:true, frame:false,
    focusable:false, skipTaskbar:true, hasShadow:false, resizable:false,
    webPreferences:isolated})
  parent.once('closed', () => close(layer))
  layer.setIgnoreMouseEvents(true)
  layer.loadFile(path.join(__dirname, 'watermark.html'), {query:{name}})
  return () => {
    if (layer.isDestroyed()) return
    if (!parent.isVisible() || parent.isMinimized()) return layer.hide()
    const {x,y,width,height} = parent.getContentBounds()
    layer.setBounds({x,y:y+header,width,height:Math.max(1,height-header)})
    if (!layer.isVisible()) layer.showInactive()
  }
}

module.exports = function workspace(win, account, send, logout) {
  const {profile, origin} = account
  const ids = partitions(profile.id)
  const wa = whatsAppWindow(BrowserWindow, ids[2], process.versions.chrome)
  const pulse = new Pulse()
  const tabs = []
  const panels = new Map()
  const home = origin + '/panel'
  const embed = home + '#/quick-contact-embed'
  const name = profile.number + ' · ' + profile.full_name
  const positionMark = watermark(win, name)
  let current, floating, sidebar = false, width = 390, serial = 0, disposed = false

  const warn = () => send('warning', 'whatsapp')
  for (const id of ids.slice(0,2)) {
    configureWork(session.fromPartition(id), origin, () => account.token, warn)
  }

  function allowed(url) {
    if (whatsapp(url)) { warn(); return false }
    if (!web(url)) { send('warning','url'); return false }
    return true
  }

  function update() {
    if (disposed || !current) return
    const history = current.wc.navigationHistory
    send('tabs', {id:current.id, slot:current.slot, url:current.url, sidebar, width,
      back:history.canGoBack(), forward:history.canGoForward(),
      tabs:tabs.map(({id,slot,title}) => ({id,slot,title}))})
  }

  function load(wc, url) {
    wc.loadURL(url).catch(error => {
      if (!disposed && !wc.isDestroyed() && error.code !== 'ERR_ABORTED') send('warning','network')
    })
  }

  function view(slot, isTab) {
    const child = new WebContentsView({webPreferences:{...isolated,partition:ids[slot-1]}})
    const wc = child.webContents
    const item = {id:++serial, slot, view:child, wc, title:'Pagoserve', url:home}
    navigation(wc, allowed, url => add(slot,url))
    // No input object or key values leave Electron.
    const activity = () => pulse.input()
    wc.on('before-input-event', activity)
    wc.on('before-mouse-event', activity)
    if (isTab) {
      const visit = (_,url,main=true) => {
        if (main === false || disposed || !web(url) || whatsapp(url)) return
        item.url = url
        pulse.navigate(url, current === item)
        update()
      }
      wc.on('did-navigate', (_,url) => visit(_,url))
      wc.on('did-navigate-in-page', visit)
      wc.on('page-title-updated', (_,title) => {
        item.title = title.slice(0,100)
        update()
      })
    }
    child.setVisible(false)
    win.contentView.addChildView(child)
    return item
  }

  function layout() {
    if (disposed || !current) return
    const [w,h] = win.getContentSize()
    const side = sidebar ? Math.min(width, Math.floor(w/2)) : 0
    current.view.setBounds({x:0,y:header,width:w-side,height:Math.max(1,h-header)})
    for (const [slot,item] of panels) {
      item.view.setVisible(sidebar && slot === current.slot)
      if (side && slot === current.slot) {
        item.view.setBounds({x:w-side,y:header,width:side,height:h-header})
      }
    }
    positionMark()
  }

  function pop() {
    if (floating && !floating.isDestroyed()) return floating.focus()
    floating = new BrowserWindow({width:400,height:680,alwaysOnTop:true,
      webPreferences:{...isolated,partition:ids[current.slot-1]}})
    navigation(floating.webContents, allowed)
    load(floating.webContents, embed)
  }

  function select(item) {
    if (!item || disposed) return
    const reopen = current && current.slot !== item.slot && floating && !floating.isDestroyed()
    if (current) current.view.setVisible(false)
    current = item
    item.view.setVisible(true)
    pulse.navigate(item.url,true,false)
    if (sidebar && !panels.has(item.slot)) {
      const panel = view(item.slot,false)
      panels.set(item.slot,panel)
      load(panel.wc, embed)
    }
    layout()
    update()
    item.wc.focus()
    if (reopen) { close(floating); pop() }
  }

  function add(slot,url=home) {
    if (disposed || !allowed(url)) return
    const item = view(slot,true)
    tabs.push(item)
    item.url = url
    select(item)
    load(item.wc,url)
    return item
  }

  function command(action,value) {
    if (disposed) return
    const item = tabs.find(t => t.id === value)
    const history = current.wc.navigationHistory
    switch (action) {
      case 'add': add(current.slot); break
      case 'slot':
        if (value === 1 || value === 2) {
          const target = tabs.find(t => t.slot === value)
          if (target) select(target)
          else add(value)
        }
        break
      case 'select': select(item); break
      case 'close':
        if (!item) return
        tabs.splice(tabs.indexOf(item),1)
        if (current === item) {
          const next = tabs.find(t => t.slot === item.slot) || tabs.at(-1)
          if (next) select(next)
          else add(item.slot)
        }
        win.contentView.removeChildView(item.view)
        item.wc.close()
        update()
        break
      case 'go': {
        const raw = String(value).trim()
        const url = /^(?:[a-z][\w+.-]*:\/\/|whatsapp:)/i.test(raw) ? raw : 'https://' + raw
        if (allowed(url)) load(current.wc,url)
        break
      }
      case 'back': if (history.canGoBack()) history.goBack(); break
      case 'forward': if (history.canGoForward()) history.goForward(); break
      case 'reload': current.wc.reload(); break
      case 'split': sidebar = !sidebar; select(current); break
      case 'width':
        if (Number.isInteger(value)) width = Math.min(600,Math.max(300,value))
        layout()
        break
      case 'float': pop(); break
      case 'wa': wa.open(); break
      case 'logout': logout(); break
      case 'sync': update(); break
    }
  }

  const focus = () => pulse.focused(win.isFocused() && !win.isMinimized())
  const blur = () => pulse.focused(false)
  win.on('focus',focus).on('blur',blur).on('minimize',blur)
  for (const event of ['resize','move','show','hide','restore','minimize']) win.on(event,layout)
  focus()
  add(1)
  return {command, pulse, dispose() {
    disposed = true
    wa.close()
    close(floating)
    for (const item of [...tabs,...panels.values()]) {
      if (!item.wc.isDestroyed()) item.wc.close()
    }
    close(win)
  }}
}
