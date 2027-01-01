'use strict'
const child = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')
const blocked = new Set([...require('./browsers.json'), 'open', 'osascript', 'xdg-open'].map(s => s.toLowerCase()))

function check(executable) {
  if (typeof executable !== 'string') return
  let real
  try { real = fs.realpathSync(executable) } catch { real = executable }
  for (const file of [executable, real]) {
    if (blocked.has(path.basename(file).toLowerCase())) {
      throw Object.assign(new Error('COWORK_EGO_ONLY: 请用 ego-browser 或 EGO MCP，禁止直接启动浏览器'), {code: 'EPERM'})
    }
  }
}

const spawn = child.ChildProcess.prototype.spawn
child.ChildProcess.prototype.spawn = function (options) {
  check(options.file)
  return spawn.call(this, options)
}
for (const fn of ['spawnSync', 'execFileSync']) {
  const original = child[fn]
  child[fn] = function (file, ...args) {
    check(file)
    return original.call(this, file, ...args)
  }
}
require('node:module').syncBuiltinESMExports()
