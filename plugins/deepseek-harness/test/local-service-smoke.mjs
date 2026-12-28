import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { copyFile, mkdir, readFile, access, mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const home = await mkdtemp(join(tmpdir(), 'dsh local '))
delete process.env.OPENDIRECTOR_ROOT
delete process.env.OPENDIRECTOR_DESKTOP_DATA
process.env.DSH_HOME = home
process.env.PYTHONIOENCODING = 'cp1252'
const windows = process.platform === 'win32'
process.env[windows ? 'USERPROFILE' : 'HOME'] = home
const bin = join(home, '.local', 'bin')
await mkdir(bin, { recursive: true })
const stub = join(bin, windows ? 'uv.exe' : 'uv')
const stubRm = { maxRetries: 10, retryDelay: 100 }
await copyFile(windows ? join(process.env.SystemRoot, 'System32', 'where.exe') : '/usr/bin/false', stub)
const hostPath = process.env.PATH
if (windows) process.env.PATH = join(process.env.SystemRoot, 'System32')
const { apply } = await import(pathToFileURL(resolve(process.argv[2], 'index.js')))
process.env.PATH = hostPath
let route, tool
const ctx = {
  inject: (_, register) => register(ctx),
  effect: (register) => register(),
  connection: {
    fetch: {
      register: (handler) => {
        route = handler
      },
    },
  },
  tools: {
    register: (handler) => {
      tool = handler
    },
  },
}
apply(ctx)
async function request(action, input) {
  const url = 'http://localhost/api/dsh-opendirector/target'
  const state = await (await route.fetch(new Request(url))).json()
  if (!action) return state
  const response = await route.fetch(
    new Request(url, {
      method: 'POST',
      headers: { 'X-OD-Connector': state.nonce },
      body: JSON.stringify({ action, input, revision: state.revision }),
    }),
  )
  const result = await response.json()
  console.log(action, response.status, result.error ?? result.connected?.kind ?? 'disconnected')
  assert.equal(response.status, 200, action + ': ' + result.error)
  return result
}
async function waitForVersion(state, reload) {
  const deadline = Date.now() + 30000
  while (state.install.checking) {
    assert.ok(Date.now() < deadline, 'Version lookup did not finish')
    await new Promise((resolve) => setTimeout(resolve, 250))
    state = await reload()
  }
  return state.install
}
try {
  assert.equal((await request()).installed, false)
  await assert.rejects(request('install'), /missingUv/)
  const failed = await request()
  assert.equal(failed.localError, 'missingUv')
  assert.equal(failed.installed, false)
  assert.equal(failed.active, '')
  assert.equal(failed.installation, undefined)
  const reopened = await import(pathToFileURL(resolve(process.argv[2], 'runtime.js')).href + '?reopen')
  const recovered = await reopened.status()
  assert.equal(recovered.localError, 'installFailed')
  assert.equal(recovered.revision, failed.revision)
  assert.equal((await waitForVersion(failed, request)).latest, undefined)
  await waitForVersion(recovered, () => reopened.status())
  await rm(stub, stubRm)
  const { privateTool } = await import(pathToFileURL(resolve(process.argv[2], 'runtime-tools.js')))
  const root = join(home, 'opendirector-connector')
  assert.equal(await privateTool(root, 'uv', false), undefined)
  if (windows) {
    const installed = execFileSync('where.exe', ['uv.exe'], { encoding: 'utf8' }).split(/\r?\n/)[0]
    await copyFile(installed, stub)
  } else {
    const uv = await privateTool(root, 'uv', true)
    assert.match(execFileSync(uv, ['--version'], { encoding: 'utf8' }), /^uv /)
    assert.equal(await privateTool(root, 'uv', false), uv)
  }
  execFileSync(
    'uv',
    [
      'run',
      '--no-project',
      '--python',
      '3.12',
      '--no-config',
      '--',
      'python',
      '-B',
      resolve(import.meta.dirname, 'mirrors.py'),
    ],
    { stdio: 'inherit' },
  )
  console.log('Simulated unavailable uv reported on install and refresh')
  const expected = execFileSync(
    'uv',
    [
      'pip',
      'compile',
      '-',
      '--no-config',
      '--no-deps',
      '--no-header',
      '--no-annotate',
      '--python',
      '3.12',
      '--only-binary',
      ':all:',
      '--prerelease',
      'disallow',
      '--refresh-package',
      'opendirector',
      '--index-url',
      'https://pypi.org/simple',
    ],
    { input: 'opendirector\n', encoding: 'utf8', timeout: 120000 },
  ).trim()
  assert.match(expected, /^opendirector==\d+\.\d+\.\d+$/)
  const initial = await (
    await route.fetch(new Request('http://localhost/api/dsh-opendirector/target?refresh'))
  ).json()
  const install = await waitForVersion(initial, request)
  assert.equal('opendirector==' + install.latest, expected)
  if (windows) {
    await rm(stub, stubRm)
    assert.equal(await privateTool(root, 'uv', false), undefined)
  }
  const projectId = crypto.randomUUID()
  let stopped
  for (const action of ['install', 'local', 'local']) {
    const state = await request(action)
    assert.equal(state.installed, true)
    assert.equal(state.connected.kind, 'local')
    assert.equal(state.localError, undefined)
    assert.equal('opendirector==' + state.local.version, expected)
    assert.equal(state.connected.version, state.local.version)
    let current = state
    const deadline = Date.now() + 30000
    while (current.local.checking) {
      assert.ok(Date.now() < deadline, 'Update check did not finish')
      await new Promise((resolve) => setTimeout(resolve, 250))
      current = await request()
    }
    assert.equal(current.local.update, undefined)
    if (action === 'install') {
      const response = await fetch(
        state.connected.url + '/api/creation/projects/' + projectId + '/commands',
        {
          method: 'POST',
          headers: { 'X-OpenDirector-Request': '1', 'Content-Type': 'application/json' },
          body: JSON.stringify({
            type: 'project.create',
            commandId: crypto.randomUUID(),
            projectId,
            payload: { name: 'Shared Studio' },
          }),
        },
      )
      assert.equal((await response.json()).status, 'applied')
    }
    const projects = await request('listProjects', state.connected.url)
    assert.equal(projects.projects[0].id, projectId)
    assert.equal(projects.projects[0].name, 'Shared Studio')
    const info = JSON.parse(await tool.execute({}, { signal: AbortSignal.timeout(30000) }))
    assert.equal(info.status, 'connected')
    assert.ok(info.catalog.length)
    assert.equal(process.env.PYTHONIOENCODING, 'cp1252')
    const record = join(home, '.opendirector', '.opendirector', 'server.json')
    assert.equal(JSON.parse(await readFile(record)).pid, state.running.pid)
    await assert.rejects(access(join(home, 'opendirector-connector', 'workspace')), { code: 'ENOENT' })
    if (action === 'install') {
      assert.equal(state.uninstallId, undefined)
      if (windows) {
        for (const tool of ['uv', 'ffmpeg', 'ffprobe']) {
          const file = await privateTool(root, tool, false)
          assert.ok(file)
          assert.ok(
            execFileSync(file, [tool === 'uv' ? '--version' : '-version'], { encoding: 'utf8' }).startsWith(
              tool + ' ',
            ),
          )
        }
      }
      await assert.rejects(request('uninstall', { id: 'runtime:' + state.local.version }), /changed/)
      process.env.DSH_HOME = join(home, 'second')
      const peer = await import(pathToFileURL(resolve(process.argv[2], 'runtime.js')) + '?peer')
      process.env.DSH_HOME = home
      await assert.rejects(peer.change('install', null, 0), /workspaceBusy/)
      await peer.change('connectLocal', state.connected.url, (await peer.status()).revision)
      const shared = await peer.status()
      assert.equal(shared.installed, false)
      assert.equal(shared.running, null)
      assert.equal(shared.local, undefined)
      assert.deepEqual(shared.connected, state.connected)
      assert.deepEqual(
        await peer.listProjects(shared.connected.url, AbortSignal.timeout(5000)),
        projects.projects,
      )
      await assert.rejects(peer.change('stop', state.running, shared.revision), /changed/)
      await peer.change('disconnect', null, (await peer.status()).revision)
      await rm(record)
      const recovered = await request()
      assert.deepEqual(recovered.running, state.running)
      assert.deepEqual(recovered.connected, state.connected)
      assert.equal(recovered.uninstallId, undefined)
      assert.equal((await peer.status()).running, null)
      await assert.rejects(request('local'), /workspaceBusy/)
    }
    const restarted = await request('restart', state.running)
    assert.notEqual(restarted.running.pid, state.running.pid)
    assert.equal(restarted.connected.kind, 'local')
    assert.equal((await request('listProjects', restarted.connected.url)).projects[0].id, projectId)
    stopped = await request('stop', restarted.running)
    assert.equal(stopped.running, null)
    assert.equal(stopped.connected, null)
    console.log(
      action,
      state.connected.version,
      'connected, listed projects, read CLI capabilities and stopped',
    )
  }
  assert.ok(stopped.uninstallId)
  await assert.rejects(request('uninstall', { id: 'stale' }), /changed/)
  assert.equal((await request()).installed, true)
  const removed = await request('uninstall', { id: stopped.uninstallId })
  assert.equal(removed.installed, false)
  assert.equal(removed.running, null)
  const fresh = await request('install')
  assert.equal(fresh.local.version, install.latest)
  assert.equal((await request('listProjects', fresh.connected.url)).projects[0].id, projectId)
  await request('stop', fresh.running)
  console.log('Uninstall and reinstall preserved the project and matched the advertised version')
} catch (error) {
  try {
    const state = await request()
    console.error('Failure state', {
      installed: state.installed,
      phase: state.phase,
      running: !!state.running,
    })
    if (state.running) await request('stop', state.running)
  } catch (cleanupError) {
    throw new AggregateError([error, cleanupError], 'Smoke and service cleanup failed')
  }
  throw error
}
await rm(home, { recursive: true, force: true, maxRetries: 10 })
