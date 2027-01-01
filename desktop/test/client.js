'use strict'
const test = require('node:test')
const assert = require('node:assert/strict')
const {EventEmitter} = require('node:events')
const fs = require('node:fs')
const path = require('node:path')
const os = require('node:os')
const {server, headers, whatsapp, cleanTop, siteKey} = require('../policy')
const {navigation, configureWork, partitions, whatsAppWindow, clearProfile} = require('../windows')
const {settings,api} = require('../account')
const Pulse = require('../pulse')

const origin = 'https://pagoserve.com'
const wa = ['https://WhatsApp.COM', 'https://stAtic.web.whatsapp.com./x',
  'https://a.whatsapp.net', 'https://wa.me/42', 'https://x.wa.me', 'WHATSAPP:send?text=a']

test('server accepts HTTPS origins and local development HTTP only', () => {
  for (const base of [origin,'http://localhost:5000','http://127.0.0.1']) assert.equal(server(base+'/'),base)
  for (const base of [...wa,'http://example.org','https://u:p@corp.test','file:///x',origin+'/user']) {
    assert.throws(() => server(base))
  }
})

test('WhatsApp stays out of work navigation and reporting', () => {
  for (const url of wa) {
    assert.equal(whatsapp(url),true)
    assert.equal(siteKey(url),null)
  }
  assert.equal(whatsapp('https://notwhatsapp.com'),false)
  assert.equal(whatsapp('https://wa.me.example.com'),false)
  const wc = new EventEmitter()
  wc.setWindowOpenHandler = fn => { wc.popup = fn }
  navigation(wc,url => !whatsapp(url),() => assert.fail())
  for (const url of wa) {
    for (const name of ['will-navigate','will-redirect','will-frame-navigate']) {
      let stopped = false
      wc.emit(name,{url,preventDefault:() => { stopped = true }})
      assert.ok(stopped)
    }
    assert.equal(wc.popup({url}).action,'deny')
  }
})

test('site aggregation discards sensitive suffixes, credentials and non-web URLs', () => {
  for (const key of ['apply','capture','l','Apply']) {
    assert.equal(siteKey(origin+'/'+key+'/short/secret?tel=1#p'),origin+'/'+key+'/:id')
  }
  assert.equal(siteKey('https://PAGOSERVE.COM:8443/12/%31%32/abcdef1234567890/a?x#y'),
    origin+'/:id/:id/:id/a')
  assert.equal(siteKey(origin+'/550e8400-e29b-41d4-a716-446655440000/a'),origin+'/:id/a')
  for (const path of ['/%23','/%3F','/%255c','/%00','/%FF']) assert.equal(siteKey(origin+path),null)
  for (const url of ['data:text/html,foo','file:///a','https://a:b@example.org']) assert.equal(siteKey(url),null)
})

test('header is recomputed on redirects and stripped case-insensitively', () => {
  const input = {'x-DESKTOP-session':'old',Accept:'text/html'}
  const first = headers(origin+':443/panel',input,origin,'session')
  assert.deepEqual(first,{Accept:'text/html','X-Desktop-Session':'session'})
  for (const url of [...wa, origin+':444',origin+'.example.org','http://pagoserve.com','https://x.pagoserve.com']) {
    assert.deepEqual(headers(url,first,origin,'session'),{Accept:'text/html'})
  }
  assert.deepEqual(headers(wa[0],input,new URL(wa[0]).origin,'token'),{Accept:'text/html'})
  const hooks = {}
  configureWork({webRequest:{onBeforeSendHeaders:fn=>{hooks.send=fn},onBeforeRequest:fn=>{hooks.request=fn}}},
    origin,()=>null,()=>{})
  hooks.send({url:origin,requestHeaders:first},d=>assert.deepEqual(d.requestHeaders,{Accept:'text/html'}))
  hooks.request({url:wa[1],resourceType:'mainFrame'},d=>assert.ok(d.cancel))
})

test('30-second pulses split foreground time, site time and unfocused time', () => {
  let now = 0
  const pulse = new Pulse(()=>now)
  pulse.focused(true)
  pulse.navigate(origin+'/x?secret',true)
  now=12
  pulse.input()
  now=20
  pulse.focused(false)
  now=30
  const d = pulse.flush()
  assert.equal(d.delta_sec,30)
  assert.equal(d.active_sec,20)
  assert.equal(d.unfocused_sec,10)
  assert.equal(d.focused_state,'unfocused')
  assert.deepEqual(d.sites,[{url:origin+'/x',visit_count:1,stay_sec:20,active_sec:20}])
  now=60
  assert.equal(pulse.flush().unfocused_sec,30)
  pulse.focused(true)
  now=120
  assert.equal(pulse.flush().active_sec,60)
  now=150
  assert.equal(pulse.flush().idle_sec,30)
})

test('idle thresholds fire once per episode and pulse caps survive suspension', () => {
  let now=0
  const p = new Pulse(()=>now)
  p.focused(true)
  for (let i=0;i<200;i++) p.navigate(origin+'/a',true)
  for (let i=0;i<200;i++) p.navigate(origin+'/s'+i,true)
  now=300
  const a=p.flush()
  assert.equal(a.sites.length,100)
  assert.equal(a.sites[0].visit_count,100)
  assert.equal(a.idle_5m_count,1)
  assert.equal(a.idle_10m_count,0)
  now=600
  const b=p.flush()
  assert.equal(b.idle_5m_count,0)
  assert.equal(b.idle_10m_count,1)
  now=200000
  const c=p.flush()
  assert.equal(c.max_idle_sec,86400)
  assert.equal(c.idle_10m_count,0)
  for (const d of [a,b,c]) {
    assert.equal(d.delta_sec,90)
    assert.ok(d.active_sec+d.idle_sec+d.unfocused_sec<=d.delta_sec)
    assert.ok(d.sites.every(s=>s.active_sec<=s.stay_sec && s.stay_sec<=d.delta_sec))
  }
})

test('clean window is a singleton, locked to web host, with no input or reporting hook', () => {
  const created=[]
  class Window {
    constructor(options) {
      this.options=options
      created.push(this)
      this.webContents=Object.assign(new EventEmitter(), {
        setWindowOpenHandler:fn=>{this.popup=fn},
        setUserAgent:ua=>{this.ua=ua},
        session:{webRequest:{onBeforeRequest:fn=>{this.filter=fn}}}
      })
    }
    async loadURL(url) { this.url=url }
    isDestroyed() { return !!this.closed }
    isMinimized() { return false }
    focus() { this.focused=true }
    show() {}
    destroy() { this.closed=true }
  }
  const window=whatsAppWindow(Window,'persist:wa-p','150.1.0')
  window.open()
  window.open()
  const [win]=created
  assert.equal(created.length,1)
  assert.equal(win.url,'https://web.whatsapp.com')
  assert.ok(win.focused)
  assert.doesNotMatch(win.ua,/Electron/)
  assert.deepEqual(win.options.webPreferences,{sandbox:true,nodeIntegration:false,contextIsolation:true,
    partition:'persist:wa-p',webviewTag:false,preload:undefined})
  for (const key of ['before-input-event','before-mouse-event','did-navigate']) assert.equal(win.webContents.listenerCount(key),0)
  for (const url of [origin,...wa,'https://web.whatsapp.com.evil.tld','http://web.whatsapp.com']) {
    assert.equal(cleanTop(url),false)
    win.filter({resourceType:'mainFrame',url},d=>assert.ok(d.cancel))
    assert.equal(win.popup({url}).action,'deny')
  }
  assert.ok(cleanTop(win.url))
  assert.ok(cleanTop('https://static.web.whatsapp.com/a'))
  window.close()
  assert.ok(win.closed)
})

test('logout cleans only this profile, including WhatsApp storage and cache', async () => {
  const cleaned = []
  const session = {fromPartition:id=>({
    webRequest:{onBeforeSendHeaders:assertNull,onBeforeRequest:assertNull},
    closeAllConnections(){},clearAuthCache(){},clearCache(){},clearData(){cleaned.push(id)}
  })}
  function assertNull(v) { assert.equal(v,null) }
  await clearProfile(session,'abc')
  assert.deepEqual(cleaned,['persist:work-abc-1','persist:work-abc-2','persist:wa-abc'])
  assert.throws(()=>partitions('../bad'))
})

test('device identity survives logout, token encryption and cleanup restart', async t => {
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'browser-'))
  t.after(()=>fs.rmSync(dir,{recursive:true,force:true}))
  const file=path.join(dir,'account.json')
  const safe={isAsyncEncryptionAvailable:async()=>true,encryptStringAsync:async s=>Buffer.from(s),
    decryptStringAsync:async b=>({result:b.toString()})}
  const a=settings(file,safe)
  await a.remember(origin,'abc','credential','zh')
  assert.ok(!fs.readFileSync(file,'utf8').includes('credential'))
  assert.equal(await settings(file,safe).token(),'credential')
  a.forget()
  const restarted=settings(file,safe)
  assert.equal(restarted.data.pending,'abc')
  assert.equal(await restarted.token(),undefined)
  restarted.cleared()
  assert.equal(restarted.data.device_id,a.data.device_id)
  assert.equal(restarted.data.pending,undefined)
  const plain=settings(file,{isAsyncEncryptionAvailable:()=>false})
  await plain.remember(origin,'xyz','temporary','es')
  assert.equal(await plain.token(),'temporary')
  if (process.platform!=='win32') assert.equal(fs.statSync(file).mode & 0o777,0o600)
})

test('desktop API never follows redirects and surfaces revocation without JSON', async t => {
  t.mock.method(globalThis,'fetch',async (url,opts)=>{
    assert.equal(opts.redirect,'error')
    assert.equal(opts.headers['X-Desktop-Session'],'example')
    assert.ok(url.startsWith(origin+'/api/work/desktop-'))
    return new Response('',{status:401})
  })
  for (const action of ['pulse','session']) {
    assert.equal((await api(origin,action,action==='pulse'?{}:null,'example')).status,401)
  }
})
