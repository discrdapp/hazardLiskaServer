// The older JWT dependencies require Node 22 on this Windows workstation.
const {existsSync} = require('node:fs')
const {join} = require('node:path')
const {spawnSync} = require('node:child_process')
if (process.platform === 'win32' && !process.env.MONGO_URI && !existsSync(join(__dirname,'.env'))) {
  require('./preview.js')
}
const node = join(__dirname, 'node_modules/node-win-x64/bin/node.exe')
if (process.platform === 'win32' && existsSync(node) && Number(process.versions.node.split('.')[0]) >= 25) {
  const child = spawnSync(node, ['server.js'], {stdio:'inherit',cwd:__dirname})
  process.exit(child.status ?? 1)
}
require('./server')
