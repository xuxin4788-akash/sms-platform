'use strict'
const { cleanTop, whatsapp, web, headers } = require('./policy')

const isolated = { contextIsolation: true, sandbox: true, nodeIntegration: false, webviewTag: false }
function partitions(id) {
  if (!/^[a-zA-Z0-9_-]{1,128}$/.test(id)) throw new Error('profile')
  return ['persist:work-' + id + '-1', 'persist:work-' + id + '-2', 'persist:wa-' + id]
}

function configureWork(s, origin, token, warn) {
  s.webRequest.onBeforeSendHeaders((d, done) => {
    done({ requestHeaders: headers(d.url, d.requestHeaders, origin, token()) })
  })
  s.webRequest.onBeforeRequest((d, done) => {
    const blocked = whatsapp(d.url)
    if (blocked && d.resourceType === 'mainFrame') warn()
    done({cancel: blocked || (d.resourceType === 'mainFrame' && !web(d.url))})
  })
}

function navigation(wc, allow, popup) {
  for (const event of ['will-navigate', 'will-redirect', 'will-frame-navigate']) {
    wc.on(event, e => {
      if (e.isMainFrame !== false && !allow(e.url)) e.preventDefault()
    })
  }
  wc.setWindowOpenHandler(({url}) => {
    if (allow(url)) popup?.(url)
    return { action: 'deny' }
  })
}

function whatsAppWindow(BrowserWindow, partition, chrome) {
  let win
  return {
    open() {
      if (win && !win.isDestroyed()) {
        if (win.isMinimized()) win.restore()
        win.show()
        win.focus()
        return
      }
      win = new BrowserWindow({width: 1120, height: 800, autoHideMenuBar: true,
        webPreferences: {...isolated, partition, preload: undefined}})
      const wc = win.webContents
      wc.setUserAgent('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 ' +
        '(KHTML, like Gecko) Chrome/' + chrome.split('.')[0] + '.0.0.0 Safari/537.36')
      navigation(wc, cleanTop)
      wc.session.webRequest.onBeforeRequest((d, done) => {
        done({cancel: d.resourceType === 'mainFrame' && !cleanTop(d.url)})
      })
      win.loadURL('https://web.whatsapp.com').catch(() => {})
    },
    close() {
      if (win && !win.isDestroyed()) win.destroy()
      win = null
    }
  }
}

async function clearProfile(session, id) {
  await Promise.all(partitions(id).map(async partition => {
    const s = session.fromPartition(partition)
    s.webRequest.onBeforeSendHeaders(null)
    s.webRequest.onBeforeRequest(null)
    await s.closeAllConnections()
    await Promise.all([s.clearData(), s.clearCache(), s.clearAuthCache()])
  }))
}
module.exports = { isolated, partitions, configureWork, navigation, whatsAppWindow, clearProfile }
