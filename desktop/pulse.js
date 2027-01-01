'use strict'
const { siteKey } = require('./policy')

// Settle elapsed whole seconds before each state transition. A suspended PC
// contributes at most the last 90 seconds, never a backlog of synthetic pulses.
class Pulse {
  constructor(clock = () => Math.floor(performance.now() / 1000)) {
    this.clock = clock
    this.last = this.inputAt = clock()
    this.focus = 'unknown'
    this.site = null
    this.reset()
  }

  reset() {
    this.sites = new Map()
    this.data = {delta_sec: 0, active_sec: 0, idle_sec: 0, unfocused_sec: 0,
      max_idle_sec: 0, idle_5m_count: 0, idle_10m_count: 0}
  }

  row(url) {
    if (!url) return
    if (!this.sites.has(url) && this.sites.size < 100) {
      this.sites.set(url, {url, visit_count: 0, stay_sec: 0, active_sec: 0})
    }
    return this.sites.get(url)
  }

  settle() {
    const now = Math.max(this.last, this.clock())
    const d = this.data
    const elapsed = Math.min(now - this.last, 90 - d.delta_sec)
    d.delta_sec += elapsed
    if (this.focus !== 'focused') {
      d.unfocused_sec += elapsed
    } else {
      const active = Math.max(0, Math.min(elapsed, this.inputAt + 60 - (now - elapsed)))
      d.active_sec += active
      d.idle_sec += elapsed - active
      const idle = now - this.inputAt
      d.max_idle_sec = Math.min(86400, Math.max(d.max_idle_sec, idle))
      for (const minutes of [5, 10]) {
        if (idle >= minutes * 60 && this.last - this.inputAt < minutes * 60) {
          d['idle_' + minutes + 'm_count'] = 1
        }
      }
      const row = elapsed && this.row(this.site)
      if (row) {
        row.stay_sec += elapsed
        row.active_sec += active
      }
    }
    this.last = now
  }

  focused(value) {
    this.settle()
    if (value && this.focus !== 'focused') this.inputAt = this.last
    this.focus = value ? 'focused' : 'unfocused'
  }

  input() {
    if (this.focus !== 'focused') return
    this.settle()
    this.inputAt = this.last
  }

  navigate(raw, visible, visit = true) {
    this.settle()
    const url = siteKey(raw)
    if (visible) this.site = url
    const row = visit && this.row(url)
    if (row) row.visit_count = Math.min(100, row.visit_count + 1)
  }

  flush() {
    this.settle()
    const data = {...this.data, focused_state: this.focus, sites: [...this.sites.values()]}
    this.reset()
    return data
  }
}
module.exports = Pulse
