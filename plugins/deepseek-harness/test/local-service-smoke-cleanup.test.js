import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import test from 'node:test'
import { promisify } from 'node:util'

const run = promisify(execFile)

const index = `import { status, change } from './runtime.js'

export function apply(ctx) {
  const nonce = 'smoke-test-nonce'
  ctx.connection.fetch.register({
    async fetch(request) {
      const reply = (data, code = 200) => Response.json(data, { status: code })
      try {
        if (request.method === 'POST') {
          if (request.headers.get('x-od-connector') !== nonce) return reply({ error: 'denied' }, 403)
          const { action } = await request.json()
          await change(action)
        }
        return reply({ ...(await status()), nonce })
      } catch (error) {
        return reply({ error: error.message }, 400)
      }
    },
  })
  ctx.tools.register({ execute: async () => '{}' })
}
`

const runtime = `import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const dir = process.env.FAKE_SMOKE_DIR
const markerFile = join(dir, 'marker.json')
const stateFile = join(dir, 'state.json')
const reopened = new URL(import.meta.url).searchParams.has('reopen')
const home = process.env.USERPROFILE || process.env.HOME
writeFileSync(join(dir, 'home.txt'), home)

let revision = 1
let localError
let pending = false
let started = false
let latest

function readState() {
  try {
    return JSON.parse(readFileSync(stateFile, 'utf8'))
  } catch {
    return {}
  }
}
function record(event) {
  let events = []
  try {
    events = JSON.parse(readFileSync(markerFile, 'utf8'))
  } catch {}
  events.push(event)
  writeFileSync(markerFile, JSON.stringify(events))
}
function startPreview() {
  if (started) return
  started = true
  pending = true
  setTimeout(() => {
    pending = false
    if (reopened) {
      const stub = join(home, '.local', 'bin', process.platform === 'win32' ? 'uv.exe' : 'uv')
      record({ type: 'reopened-preview-resolved', stubExists: existsSync(stub) })
    }
  }, reopened ? 1200 : 50)
}

export async function status() {
  const persisted = readState()
  if (persisted.revision) revision = persisted.revision
  if (reopened && persisted.localError) localError = persisted.localError
  const installed = Boolean(persisted.installed)
  const active = persisted.active || ''
  if (!installed && !active) {
    startPreview()
    return {
      revision,
      installed,
      active,
      localError,
      installation: undefined,
      install: { latest, checking: pending },
    }
  }
  return { revision, installed, active, localError, installation: undefined, install: undefined }
}

export async function change(action) {
  if (action !== 'install') throw Error('invalid')
  localError = 'missingUv'
  writeFileSync(
    stateFile,
    JSON.stringify({
      revision: readState().revision ? readState().revision + 1 : 2,
      localError: 'installFailed',
      installed: false,
      active: '',
      home,
    }),
  )
  throw Error('missingUv')
}
`

const runtimeTools = `import { existsSync } from 'node:fs'
import { join } from 'node:path'

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

export async function privateTool(root, tool, install) {
  if (install) throw Error('unexpected tool install')
  const marker = join(process.env.FAKE_SMOKE_DIR, 'marker.json')
  const deadline = Date.now() + 10000
  while (!existsSync(marker)) {
    if (Date.now() >= deadline) throw Error('preview did not settle')
    await delay(25)
  }
  throw Error('stop-after-cleanup')
}
`

test('local-service smoke waits for the reopened runtime preview before deleting the stub uv', async (t) => {
  const dir = await mkdtemp(join(tmpdir(), 'dsh-smoke-race-'))
  t.after(async () => {
    try {
      const home = await readFile(join(dir, 'home.txt'), 'utf8')
      await rm(home, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 })
    } catch {}
    await rm(dir, { recursive: true, force: true })
  })
  const pkg = join(dir, 'package')
  await mkdir(pkg, { recursive: true })
  await writeFile(join(pkg, 'index.js'), index)
  await writeFile(join(pkg, 'runtime.js'), runtime)
  await writeFile(join(pkg, 'runtime-tools.js'), runtimeTools)

  let failure
  try {
    await run(process.execPath, [resolve(import.meta.dirname, 'local-service-smoke.mjs'), pkg], {
      env: { ...process.env, FAKE_SMOKE_DIR: dir },
      timeout: 20000,
    })
  } catch (error) {
    failure = error
  }
  assert.ok(failure, 'the fake runtime should stop the smoke after the cleanup step')
  assert.match(String(failure.stderr), /stop-after-cleanup/)
  const events = JSON.parse(await readFile(join(dir, 'marker.json'), 'utf8'))
  const resolved = events.find((event) => event.type === 'reopened-preview-resolved')
  assert.ok(resolved, 'the reopened runtime preview should settle')
  assert.equal(resolved.stubExists, true, 'stub uv was deleted while the reopened preview still ran')
})
