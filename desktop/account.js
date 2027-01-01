'use strict'
const fs = require('node:fs')
const crypto = require('node:crypto')
const {server} = require('./policy')
const {partitions} = require('./windows')

function settings(file, storage) {
  let data = fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) :
    {origin:'https://pagoserve.com', device_id:crypto.randomUUID(), lang:'es'}

  function save(next) {
    const tmp = file + '.tmp'
    fs.writeFileSync(tmp, JSON.stringify(next), {mode:0o600})
    fs.renameSync(tmp, file)
    data = next
  }
  if (!fs.existsSync(file)) save(data)
  return {
    get data() { return data },
    async token() {
      if (!data.encrypted) return data.token
      const {result} = await storage.decryptStringAsync(Buffer.from(data.encrypted, 'base64'))
      const saved = JSON.parse(result)
      if (saved.origin !== data.origin || saved.id !== data.id) throw new Error('profile')
      return saved.token
    },
    async remember(origin, id, token, lang) {
      partitions(id)
      const secret = await storage.isAsyncEncryptionAvailable() ?
        {encrypted:(await storage.encryptStringAsync(JSON.stringify({origin:server(origin), id, token}))).toString('base64')} : {token}
      save({device_id:data.device_id, origin:server(origin), id, lang, ...secret})
    },
    forget() {
      // Keep the cleanup intent across crashes. No login until all partitions clear.
      save({device_id:data.device_id, origin:data.origin, lang:data.lang, pending:data.id || data.pending})
    },
    cleared() { save({...data, pending:undefined}) }
  }
}

async function api(origin, action, body, token) {
  const options = {method:body ? 'POST' : 'GET', redirect:'error',
    signal:AbortSignal.timeout(10000), headers:{}}
  if (body) {
    options.headers['Content-Type'] = 'application/json'
    options.body = JSON.stringify(body)
  }
  if (token) options.headers['X-Desktop-Session'] = token
  const response = await fetch(server(origin) + '/api/work/desktop-' + action, options)
  if (response.status === 401) return {status:401}
  return {status:response.status, data:await response.json()}
}
module.exports = {settings, api}
