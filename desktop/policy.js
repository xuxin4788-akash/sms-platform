'use strict'

function web(raw) {
  try {
    const u = new URL(raw)
    if (['http:', 'https:'].includes(u.protocol) && !u.username && !u.password) return u
  } catch {}
}

function whatsapp(raw) {
  try {
    const u = new URL(raw)
    return u.protocol === 'whatsapp:' ||
      /(^|\.)(whatsapp\.com|whatsapp\.net|wa\.me)$/i.test(u.hostname.replace(/\.+$/, ''))
  } catch { return false }
}

function cleanTop(raw) {
  const u = web(raw)
  return !!u && u.protocol === 'https:' && !u.port &&
    /^(?:(?:static|media)(?:-[a-z0-9-]+)?\.)?web\.whatsapp\.com$/.test(u.hostname)
}

function server(raw) {
  const u = web(raw)
  if (!u || whatsapp(raw) || u.pathname !== '/' || u.search || u.hash ||
      (u.protocol !== 'https:' && !['localhost', '127.0.0.1'].includes(u.hostname))) {
    throw new Error('server')
  }
  return u.origin
}

function headers(raw, existing, origin, token) {
  const result = Object.fromEntries(Object.entries(existing)
    .filter(([key]) => key.toLowerCase() !== 'x-desktop-session'))
  if (token && web(raw)?.origin === origin && !whatsapp(raw)) result['X-Desktop-Session'] = token
  return result
}

// Keep only what desktop_watch.activity.site_key can aggregate.
function siteKey(raw) {
  if (!raw || raw.length > 4096 || /[\\\p{C}]/u.test(raw) || whatsapp(raw)) return null
  const u = web(raw)
  if (!u || u.port === '0') return null
  const host = u.hostname.replace(/\.+$/, '')
  if (!/^[a-z0-9.-]{1,253}$/.test(host) || host.includes('..')) return null
  let path
  try { path = decodeURIComponent(u.pathname) } catch { return null }
  if (/[\\%?#\p{C}]/u.test(path)) return null
  const parts = []
  for (const segment of path.split('/').filter(Boolean)) {
    if (/^(apply|capture|l)$/i.test(parts.at(-1))) {
      parts.push(':id')
      break
    }
    parts.push(/^\p{Nd}+$/u.test(segment) || [...segment].length >= 16 ? ':id' : segment)
  }
  const group = '/' + parts.join('/')
  if (Buffer.byteLength(group) > 1024) return null
  return u.protocol + '//' + host + encodeURI(group)
}

module.exports = { web, whatsapp, cleanTop, server, headers, siteKey }
