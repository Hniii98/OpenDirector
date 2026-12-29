import test from "node:test";
import assert from "node:assert/strict";
import { eventSchema, formatMediaDisclosure, proxyRequest, videoPlayback, Host, startupDeadline } from "../src/host.mjs";
import { messages } from "../src/locale.mjs";
import { migrationMessages } from "../src/migration-locale.mjs";
import { registerCommand } from "../src/command.mjs";
import { mkdtemp, readlink, rm, writeFile, readFile, realpath, open } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { randomUUID } from "node:crypto";
import { setTimeout as delay } from "node:timers/promises";
import { spawnSync } from "node:child_process";
import desktop from "../package.json" with { type: 'json' };
import { createUpdates } from "../src/updates.mjs";
import { permissionGranted } from "../src/permissions.mjs";

// Host
test('Host readiness rejects foreign origins and malformed control messages', () => {
  const ready = { type: 'ready', version: 1, runtime: {}, workspace: '/path/to/workspace' };
  for (const url of ['https://evil.test', 'http://localhost:80', 'http://127.0.0.1:42/?token=x', 'http://u:p@127.0.0.1:42']) {
    assert.equal(eventSchema.safeParse({ ...ready, url }).success, false);
  }
  assert.equal(eventSchema.safeParse({ ...ready, url: 'http://127.0.0.1:23456' }).success, true);
});

test('Windows cold imports leave time for host setup without repeated starting events delaying failure', t => {
  const clock = t.mock.timers;
  clock.enable({ apis: ['Date', 'setTimeout'], now: 0 });
  const expired = [];
  const launch = (id, platform = 'win32') => startupDeadline(() => expired.push(id), platform);
  const slow = launch('slow');
  const ready = launch('ready');
  launch('silent');
  launch('mac', 'darwin');
  clock.tick(90_000);
  assert.deepEqual(expired, ['mac']);
  slow.starting();
  ready.starting();
  clock.tick(30_000);
  assert.deepEqual(expired, ['mac', 'silent']);
  ready.close();
  slow.starting();
  clock.tick(30_000);
  assert.deepEqual(expired, ['mac', 'silent', 'slow']);
});

test('Proxy forwards only the owned Host and streams media range responses', async () => {
  const host = { url: 'http://127.0.0.1:18000' };
  let calls = 0;
  const fetcher = async (url, options) => {
    calls += 1;
    assert.equal(url, host.url + '/api/media');
    assert.equal(options.headers.get('range'), 'bytes=2-4');
    assert.equal(options.headers.has('cookie'), false);
    assert.equal(options.redirect, 'manual');
    return new Response('abc', { status: 206, headers: { 'content-range': 'bytes 2-4/10', 'set-cookie': 'secret=x', 'connection': 'close' } });
  };
  const response = await proxyRequest(new Request('opendirector://app/api/media', { headers: { range: 'bytes=2-4', cookie: 'x=y' } }), host, fetcher);
  assert.equal(response.status, 206);
  assert.equal(response.headers.get('content-range'), 'bytes 2-4/10');
  assert.equal(response.headers.has('set-cookie'), false);
  assert.equal(await response.text(), 'abc');
  assert.equal((await proxyRequest(new Request('opendirector://other/api/media'), host, fetcher)).status, 403);
  assert.equal((await proxyRequest(new Request('opendirector://app//other.test/media'), host, fetcher)).status, 403);
  assert.equal(calls, 1);
});

test('Native dialogs have matching bilingual keys', () => {
  assert.deepEqual(Object.keys(messages['en-US']).sort(), Object.keys(messages['zh-CN']).sort());
  for (const key of ['reasons', 'statuses']) {
    assert.deepEqual(Object.keys(migrationMessages['en-US'][key]).sort(), Object.keys(migrationMessages['zh-CN'][key]).sort());
  }
  assert.deepEqual(Object.keys(migrationMessages['en-US']).sort(), Object.keys(migrationMessages['zh-CN']).sort());
});

test('Command registration preserves existing files and supports repeated installation', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'od-command-'));
  const destination = join(directory, 'opendirector');
  const launcher = join(directory, 'launcher');
  try {
    await writeFile(destination, 'another installation');
    await assert.rejects(registerCommand({ destination, launcher }), /command_collision/);
    assert.equal(await readFile(destination, 'utf8'), 'another installation');
    await rm(destination);
    assert.equal(await registerCommand({ destination, launcher }), 'installed');
    if (process.platform !== 'win32') assert.equal(await readlink(destination), launcher);
    assert.equal(await registerCommand({ destination, launcher }), 'already_installed');
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test('Proxy never follows redirects from the local Host', async () => {
  const response = await proxyRequest(new Request('opendirector://app/api/test'),
    { url: 'http://127.0.0.1:18000' },
    async () => new Response(null, { status: 302, headers: { location: 'https://other.test' } }));
  assert.equal(response.status, 502);
});

test('Concurrent command installs preserve the winning launcher', async () => {
  const directory = await mkdtemp(join(tmpdir(), 'od-command-race-'));
  const destination = join(directory, 'opendirector');
  const launchers = ['first', 'second'].map(name => join(directory, name));
  try {
    const results = await Promise.allSettled(launchers.map(launcher =>
      registerCommand({ destination, launcher })));
    const winner = results.findIndex(result => result.status === 'fulfilled');
    assert.notEqual(winner, -1);
    assert.deepEqual(results[winner], { status: 'fulfilled', value: 'installed' });
    assert.match(results[1 - winner].reason?.message ?? '', /^command_collision$/);
    if (process.platform === 'win32') {
      assert.equal(await readFile(destination, 'utf8'), `@"${launchers[winner]}" %*\r\n`);
    } else {
      assert.equal(await readlink(destination), launchers[winner]);
    }
  } finally { await rm(directory, { recursive: true, force: true }); }
});

test('Proxy can forward the first upload chunk before the producer finishes', async () => {
  let producer;
  const body = new ReadableStream({ start(controller) { producer = controller; } });
  const cancellation = new AbortController();
  const request = new Request('opendirector://app/api/creation/projects/project/uploads/handle', {
    method: 'PUT', body, duplex: 'half', signal: cancellation.signal,
    headers: { 'x-asset-name': 'video.mp4' },
  });
  producer.enqueue(Uint8Array.of(1, 2, 3));

  let firstChunk;
  const forwarded = proxyRequest(request, { url: 'http://127.0.0.1:18000' },
    async (_url, options) => {
      assert.equal(options.method, 'PUT');
      assert.equal(options.duplex, 'half');
      assert.equal(options.headers.get('x-asset-name'), 'video.mp4');
      const reader = options.body.getReader();
      firstChunk = await reader.read();
      assert.equal(options.signal.aborted, false);
      await new Promise(resolve => options.signal.addEventListener('abort', resolve, { once: true }));
      await reader.cancel();
      return new Response(null, { status: 204 });
    });

  try {
    // Allow both the proxy and stream reader to advance without closing the source.
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(firstChunk, { value: Uint8Array.of(1, 2, 3), done: false });
  } finally {
    producer.close();
    cancellation.abort();
    await forwarded;
  }
});

test('session release survives renderer teardown without disabling other request cancellation', async () => {
  for (const method of ['DELETE', 'PUT']) {
    const request = new Request('opendirector://app/api/creation/sessions/id', { method });
    await proxyRequest(request, { url: 'http://127.0.0.1:18000' }, async (_, options) => {
      assert.equal(options.signal, method === 'DELETE' ? undefined : request.signal);
      return new Response('{}');
    });
  }
});

test('Desktop video playback signs one revision and preserves its Range response', async () => {
  const project = '11111111-1111-4111-8111-111111111111';
  const asset = '22222222-2222-4222-8222-222222222222';
  const playback = videoPlayback();
  const url = playback.issue(project, asset, 3);
  const host = { url: 'http://127.0.0.1:18000' };
  assert.ok(url);
  assert.equal(playback.issue(project, '../outside', 3), undefined);
  assert.equal(playback.issue(project, asset, Number.MAX_SAFE_INTEGER + 1), undefined);
  let calls = 0;
  const forward = async (target, options) => {
    calls += 1;
    assert.equal(target, host.url + '/api/creation/projects/' + project + '/assets/' + asset + '/content?revision=3');
    assert.equal(options.headers.get('x-opendirector-request'), '1');
    assert.equal(options.headers.get('accept-encoding'), 'identity');
    assert.equal(options.headers.get('range'), 'bytes=5-7');
    for (const name of ['origin', 'cookie', 'authorization']) assert.equal(options.headers.has(name), false);
    return new Response('abc', {status: 206, headers: {
      'Content-Type': 'video/mp4', 'Content-Length': '3', 'Content-Range': 'bytes 5-7/15',
      'Accept-Ranges': 'bytes', 'ETag': '"source-fingerprint"',
    }});
  };
  for (const request of [
    new Request(url.replace('/3/', '/4/')),
    new Request(url.replace(asset, project)),
    new Request(url + '?revision=4'),
    new Request(url, {method: 'POST'}),
    new Request(url, {headers: {origin: 'https://foreign.example'}}),
  ]) assert.equal((await proxyRequest(request, host, forward, playback)).status, 403);
  assert.equal((await proxyRequest(new Request(url), host, forward, videoPlayback())).status, 403);
  assert.equal(calls, 0);

  const response = await proxyRequest(new Request(url, {headers: {
    range: 'bytes=5-7', cookie: 'private', authorization: 'private', origin: 'opendirector://app',
  }}), host, forward, playback);
  assert.equal(response.status, 206);
  assert.equal(response.headers.get('content-length'), '3');
  assert.equal(response.headers.get('content-range'), 'bytes 5-7/15');
  assert.equal(response.headers.get('etag'), '"source-fingerprint"');
  assert.equal(await response.text(), 'abc');
  assert.equal(calls, 1);

  const read = async response => proxyRequest(new Request(url), host, async () => response, playback);
  let text = await read(new Response('<h1>not video</h1>', {headers: {
    'Content-Type': 'text/html', 'Content-Length': '18',
  }}));
  assert.equal(text.status, 502);
  assert.equal(await text.text(), '');
  text = await read(new Response('original unavailable', {status: 409}));
  assert.equal(text.status, 409);
  assert.equal(await text.text(), '');
  text = await read(new Response(null, {status: 416, headers: {'Content-Range': 'bytes */15'}}));
  assert.equal(text.status, 416);
  assert.equal(text.headers.get('content-range'), 'bytes */15');
});

// Packaged host
test('Desktop packaging uses the shared OpenDirector logo', async () => {
  const project = new URL('../', import.meta.url);
  const logo = new URL('../web/src/assets/open_director_logo.png', project);
  assert.equal(await realpath(new URL(desktop.build.icon, project)), await realpath(logo));
});

const runtime = process.env.OPENDIRECTOR_DESKTOP_RUNTIME;
const executable = process.env.OPENDIRECTOR_DESKTOP_EXECUTABLE ?? (runtime && resolve(runtime, '../..',
  process.platform === 'darwin' ? 'MacOS/OpenDirector' : process.platform === 'win32' ? 'OpenDirector.exe' : 'opendirector-desktop'));
test('Packaged Python serves local web and API, writes discovery file, inspects work and stops on EOF', { skip: !runtime }, async () => {
  const root = resolve(runtime);
  const manifest = JSON.parse(await readFile(join(root, 'manifest.json'), 'utf8'));
  const directory = await mkdtemp(join(tmpdir(), 'od-host-'));
  const file = await open(join(directory, 'host.log'), 'w');
  const log = file.createWriteStream({ autoClose: false });
  let host;
  try {
    const updates = createUpdates({ current: manifest.application, packaged: true, directory, log() {}, notify() {} });
    const snapshot = updates.snapshot;
    const prefix = '修复当前版本支持。'.padEnd(8191, 'a');
    updates.snapshot = async () => ({ ...await snapshot(), notes: prefix + '🚀' });
    host = new Host({ python: join(root, manifest.python), directory, updates,
      env: { ...process.env, OPENDIRECTOR_DESKTOP_EXECUTABLE: executable, OPENDIRECTOR_ROOT: directory, PATH: join(root, 'bin') }, log,
      onExit: () => {} });
    const ready = await host.ready;
    assert.equal(ready.runtime.agent, desktop.devDependencies['@earendil-works/pi-coding-agent']);
    assert.equal((await fetch(host.url + '/')).status, 200);
    assert.equal((await fetch(host.url + '/api/health')).status, 403);
    const discovery = JSON.parse(await readFile(join(directory, '.opendirector/server.json'), 'utf8'));
    assert.equal(discovery.url, host.url);
    assert.equal(discovery.mode, 'desktop');
    const response = await fetch(host.url + '/api/health', { headers: {
      'X-OpenDirector-Request': '1' } });
    assert.deepEqual(await response.json(), { status: 'ok' });
    const headers = { 'X-OpenDirector-Request': '1', 'Content-Type': 'application/json' };
    const state = await (await fetch(host.url + '/api/updates', { headers })).json();
    assert.equal(state.notes, prefix + '\uFFFD');
    assert.equal((await fetch(host.url + '/api/health', { headers })).status, 200);
    assert.equal(state.current, manifest.application);
    assert.equal(state.installation, 'desktop');
    assert.equal(state.automatic, true);
    const change = await fetch(host.url + '/api/updates/automatic', {
      headers, method: 'POST', body: JSON.stringify({ enabled: false }),
    });
    assert.equal(change.status, 200);
    assert.equal((await updates.snapshot()).automatic, false);
    const threeLicense = await fetch(host.url + '/assets/motion-templates/LICENSE');
    assert.equal(threeLicense.status, 200);
    assert.match(await threeLicense.text(), /three\.js authors/);
    const ownSession = randomUUID();
    const otherSession = randomUUID();
    host.registerSession(ownSession);
    for (const [session, name] of [[ownSession, 'Owned'], [otherSession, 'Other']]) {
      const projectId = randomUUID();
      const headers = { 'X-OpenDirector-Request': '1',
        'X-OpenDirector-Session': session, 'Content-Type': 'application/json' };
      const response = await fetch(host.url + `/api/creation/projects/${projectId}/commands`, {
        method: 'POST', headers, body: JSON.stringify({ commandId: randomUUID(), projectId,
          type: 'project.create', expectedVersions: [], payload: { name } }),
      });
      assert.equal(response.status, 200, await response.text());
      assert.equal((await fetch(host.url + `/api/creation/projects/${projectId}/open`, { method: 'POST', headers })).status, 200);
    }
    const work = await host.inspect();
    assert.equal(work.agents + work.generations + work.tools, 0);
    host.stopping = true;
    host.child.stdin.end();
    const deadline = setTimeout(() => host.child.kill('SIGKILL'), 20_000);
    try { assert.equal(await host.closed, 0); } finally { clearTimeout(deadline); }
    const inspection = spawnSync(join(root, manifest.python), ['-I', '-B', '-c', "import sqlite3,sys,json; db=sqlite3.connect(sys.argv[1]); print(json.dumps([r[0] for r in db.execute('SELECT id FROM sessions')]))", join(directory, '.opendirector/catalog.sqlite3')], { encoding: 'utf8' });
    assert.equal(inspection.status, 0, inspection.stderr);
    const sessions = JSON.parse(inspection.stdout);
    assert.equal(sessions.includes(ownSession), false);
    assert.equal(sessions.includes(otherSession), true);
  } finally {
    await host?.stop();
    log.end();
    await file.close();
    await rm(directory, { force: true, recursive: true });
  }
});

test('Packaged migration detects the legacy catalog and publishes only after confirmation', { skip: !runtime }, async () => {
  const root = resolve(runtime);
  const manifest = JSON.parse(await readFile(join(root, 'manifest.json'), 'utf8'));
  const python = join(root, manifest.python);
  const directory = await realpath(await mkdtemp(join(tmpdir(), 'od-host-migration-')));
  const logFile = await open(join(directory, 'host.log'), 'w');
  const log = logFile.createWriteStream({ autoClose: false });
  const home = join(directory, 'home');
  const env = { ...process.env, OPENDIRECTOR_DESKTOP_EXECUTABLE: executable, HOME: home, USERPROFILE: home,
    APPDATA: join(home, 'AppData'), XDG_CONFIG_HOME: join(home, '.config'), PATH: join(root, 'bin') };
  delete env.OPENDIRECTOR_ROOT;
  delete env.OPENDIRECTOR_DESKTOP_DATA;
  let host;
  try {
    const projectId = randomUUID();
    const legacy = spawnSync(python, ['-I', '-B', '-c', [
      'from uuid import uuid4',
      'from opendirector.domain.creation.commands import parse_command',
      'from opendirector.infrastructure.creation_projects import CreationProjects',
      'from opendirector.infrastructure.local_projects import LocalProjects',
      'from opendirector.installation import legacy_workspace',
      'from opendirector.wiring import configure_runtime',
      'configure_runtime()',
      'old = CreationProjects(LocalProjects(legacy_workspace()))',
      `command = parse_command(dict(type='project.create', projectId='${projectId}', commandId=uuid4(), payload={'name': 'Upgrade fixture'}))`,
      "assert old.execute(command).status == 'applied'",
      'print(old.root / str(command.projectId) / "project.json")',
    ].join('\n')], { env, encoding: 'utf8' });
    assert.equal(legacy.status, 0, legacy.stderr);
    const original = await readFile(legacy.stdout.trim());
    host = new Host({ python, directory, env, log, port: 0, onExit: () => {} });
    const ready = await host.ready;
    assert.equal(ready.workspace, join(home, '.opendirector'));
    const preview = await host.migration();
    assert.equal(preview.total, 1, JSON.stringify(preview));
    assert.equal(preview.blocker, null, JSON.stringify(preview));
    const destination = join(ready.workspace, 'projects', projectId, 'project.json');
    await assert.rejects(readFile(destination), { code: 'ENOENT' });

    assert.equal((await host.migration('/start', {})).phase, 'running');
    let result;
    const deadline = Date.now() + 10_000;
    do {
      await delay(100);
      result = await host.migration('/status');
    } while (result.phase === 'running' && Date.now() < deadline);
    assert.equal(result.phase, 'finished', JSON.stringify(result));
    assert.equal(result.results[0].status, 'copied', JSON.stringify(result));
    assert.deepEqual(await readFile(destination), original);
    assert.deepEqual(await readFile(legacy.stdout.trim()), original);
    assert.equal((await host.migration()).total, 0);
  } finally {
    await host?.stop();
    log.end();
    await logFile.close();
    await rm(directory, { recursive: true, force: true });
  }
});

// Permissions
const app = 'opendirector://app/';
const allowed = ['clipboard-sanitized-write'];

test('The application page receives the clipboard permission its controls use', () => {
  for (const permission of allowed) {
    assert.equal(permissionGranted(permission, app), true, permission);
    assert.equal(permissionGranted(permission, 'opendirector://app/canvas?x=1'), true, permission);
    assert.equal(permissionGranted(permission, 'opendirector://app'), true, permission);
  }
});

test('Clipboard reads stay denied while sanitized writes are granted', () => {
  assert.equal(permissionGranted('clipboard-read', app), false);
  assert.equal(permissionGranted('clipboard-read', 'opendirector://app/canvas'), false);
  assert.equal(permissionGranted('clipboard-sanitized-write', app), true);
});

test('Other renderer permissions stay denied', () => {
  for (const permission of ['fullscreen', 'automatic-fullscreen', 'media', 'display-capture',
    'geolocation', 'notifications', 'midi', 'pointerLock', 'openExternal', 'fileSystem', 'serial',
    'usb', 'unknown', '']) {
    assert.equal(permissionGranted(permission, app), false, permission);
  }
});

test('The granted permissions do not extend to other origins', () => {
  for (const origin of ['https://example.com/', 'file:///C:/tmp/a.html', 'opendirector://other/',
    'opendirector://app:8080/', 'opendirector://app@evil.com/', 'opendirector://x.app/',
    '', undefined, null, 'null', 'not a url']) {
    for (const permission of allowed) {
      assert.equal(permissionGranted(permission, origin), false, `${permission} on ${String(origin)}`);
    }
  }
});

test('pending media playback pins the owning session without exposing a path or a privileged header', async () => {
  const playback = videoPlayback();
  const project = '22222222-2222-4222-8222-222222222222';
  const session = '33333333-3333-4333-8333-333333333333';
  const task = '44444444-4444-4444-8444-444444444444';
  assert.equal(playback.issueImport(project, session, '../no'), undefined);
  const previewId = '55555555-5555-4555-8555-555555555555';
  assert.equal(playback.issueImport(project, session, task), undefined);
  const url = playback.issueImport(project, session, task, previewId);
  assert.notEqual(url, playback.issueImport(project, session, task, project));
  const host = { url: 'http://127.0.0.1:18000' };
  const forward = async (target, options) => {
    assert.equal(target, host.url + '/api/creation/projects/' + project + '/linked-imports/' + task + '/content?previewId=' + previewId);
    assert.equal(options.headers.get('x-opendirector-session'), session);
    assert.equal(options.headers.has('x-opendirector-media'), false);
    return new Response('abc', {status: 206, headers: {
      'Content-Type': 'audio/wav', 'Content-Length': '3', 'Content-Range': 'bytes 0-2/4',
    }});
  };
  assert.equal((await proxyRequest(new Request(url.replace(task, project)), host, forward, playback)).status, 403);
  const request = new Request(url, { headers: {'x-opendirector-media': 'unsafe', 'range': 'bytes=0-2'} });
  assert.equal((await proxyRequest(request, host, forward, playback)).status, 206);
  const streaming = await proxyRequest(new Request(url), host, async () => new Response("abc", {
    status: 206, headers: { "Content-Type": "audio/wav", "Content-Range": "bytes 0-2/4",
      "X-OpenDirector-Preview-Length": "3" },
  }), playback);
  assert.equal(streaming.status, 206);
  assert.equal(streaming.headers.get("content-length"), "3");
  assert.equal(streaming.headers.has("x-opendirector-preview-length"), false);
  assert.equal(await streaming.text(), "abc");
});

test('formatMediaDisclosure includes helper providers, skips local pipeline steps, and returns null when local-only', () => {
  const scope = {
    local: false,
    provider: { url: 'https://api.example.com/v1/images', modelId: 'img-pro' },
    storage: { bucket: 'uploads', region: 'us-east-1' },
    helper: { provider: { url: 'https://helper.example.com/v1/chat', modelId: 'helper-1' }, storage: null },
    inputs: [{ name: 'clip\none.mp4' }, { name: 'ref\ttwo.png' }],
  };
  assert.equal(
    formatMediaDisclosure(scope),
    'https://api.example.com · img-pro · uploads (us-east-1)\n+ https://helper.example.com · helper-1\nclip one.mp4, ref two.png',
  );
  const pipeline = {
    stepA: { local: true, provider: { url: 'http://127.0.0.1:8000', modelId: 'local' }, inputs: [{ name: 'a.mp4' }] },
    stepB: { local: false, provider: { url: 'https://remote.example.com/gen', modelId: 'vid-1' }, inputs: [{ name: 'b.mp4' }] },
  };
  assert.equal(formatMediaDisclosure(pipeline), 'https://remote.example.com · vid-1\nb.mp4');
  assert.equal(formatMediaDisclosure({ ...scope, storage: { bucket: 'uploads' }, helper: undefined }),
    'https://api.example.com · img-pro · uploads\nclip one.mp4, ref two.png');
  assert.equal(formatMediaDisclosure({ ...scope, provider: { url: 'not-a-url', modelId: 'img-pro' } }), null);
  assert.equal(formatMediaDisclosure({ ...scope, provider: { url: 'file:///etc/passwd', modelId: 'img-pro' } }), null);
  assert.equal(formatMediaDisclosure({ ...scope, provider: { url: 'https://api.example.com', modelId: '  ' } }), null);
  assert.equal(formatMediaDisclosure({ ...scope, inputs: [{ name: 123 }] }), null);
  assert.equal(formatMediaDisclosure({
    ...scope,
    provider: { url: 'https://api.example.com', modelId: 'img\npro' },
    storage: { bucket: 'b\tu', region: 'us\r1' },
    helper: undefined,
  }), 'https://api.example.com · img pro · b u (us 1)\nclip one.mp4, ref two.png');
  assert.equal(formatMediaDisclosure({ ...scope, helper: { provider: { url: 'bad', modelId: 'h' } } }), null);
  assert.equal(formatMediaDisclosure({ stepA: pipeline.stepA }), null);
  assert.equal(formatMediaDisclosure(null), null);
});

test('videoPlayback release revokes only the owning session and clear revokes all sessions', () => {
  const playback = videoPlayback();
  const project = '22222222-2222-4222-8222-222222222222';
  const sessionA = '33333333-3333-4333-8333-333333333333';
  const sessionB = '66666666-6666-4666-8666-666666666666';
  const task = '44444444-4444-4444-8444-444444444444';
  const previewId = '55555555-5555-4555-8555-555555555555';
  const urlA = playback.issueImport(project, sessionA, task, previewId);
  const urlB = playback.issueImport(project, sessionB, task, previewId);
  assert.ok(playback.resolve(new URL(urlA)));
  assert.ok(playback.resolve(new URL(urlB)));
  playback.release(sessionA);
  assert.equal(playback.resolve(new URL(urlA)), undefined);
  assert.ok(playback.resolve(new URL(urlB)));
  playback.clear();
  assert.equal(playback.resolve(new URL(urlB)), undefined);
});

test('Host selection requests map HTTP errors and network failures to safe error codes', async (t) => {
  const { Writable } = await import('node:stream');
  const dir = await mkdtemp(join(tmpdir(), 'od-host-sel-'));
  const log = new Writable({ write(_chunk, _enc, cb) { cb(); } });
  const host = new Host({
    python: process.execPath,
    env: process.env,
    directory: dir,
    log,
    onExit() {},
    port: 0,
    updates: {},
    mediaProfile: dir,
  });
  host.ready.catch(() => {});
  host.url = 'http://127.0.0.1:1';
  const origFetch = globalThis.fetch;
  t.after(async () => {
    globalThis.fetch = origFetch;
    if (host.child.exitCode === null) {
      await new Promise(resolve => {
        host.child.once('close', resolve);
        host.child.kill('SIGKILL');
      });
    }
    await rm(dir, { recursive: true, force: true });
  });
  globalThis.fetch = async () => new Response(JSON.stringify({ code: 'source_unauthorized', detail: 'bad' }), { status: 409 });
  assert.deepEqual(
    await host.importLinked({ project: 'p', session: 's' }, ['/tmp/a.mp4']),
    { errorCode: 'source_unauthorized' },
  );
  assert.deepEqual(
    await host.archive({ project: 'p', session: 's', locale: 'en-US' }, 'open', '/tmp/a.canvas', {}),
    { errorCode: 'source_unauthorized', message: 'bad' },
  );
  globalThis.fetch = async () => { throw new TypeError('fetch failed'); };
  assert.deepEqual(
    await host.mediaDisclosure({ project: 'p', session: 's', command: {} }),
    { errorCode: 'storage_unavailable' },
  );
  assert.deepEqual(
    await host.relink({ project: 'p', session: 's', operationId: 'o', commandId: 'c', assetId: 'a', bindingVersion: 1 }, '/tmp/a.mp4'),
    { errorCode: 'storage_unavailable' },
  );
});

test('Host importLinked forwards selectionId and returns tasks carrying it', async (t) => {
  const { Writable } = await import('node:stream');
  const dir = await mkdtemp(join(tmpdir(), 'od-host-sel-id-'));
  const log = new Writable({ write(_chunk, _enc, cb) { cb(); } });
  const host = new Host({
    python: process.execPath,
    env: process.env,
    directory: dir,
    log,
    onExit() {},
    port: 0,
    updates: {},
    mediaProfile: dir,
  });
  host.ready.catch(() => {});
  host.url = 'http://127.0.0.1:1';
  const origFetch = globalThis.fetch;
  const calls = [];
  t.after(async () => {
    globalThis.fetch = origFetch;
    if (host.child.exitCode === null) {
      await new Promise(resolve => {
        host.child.once('close', resolve);
        host.child.kill('SIGKILL');
      });
    }
    await rm(dir, { recursive: true, force: true });
  });
  globalThis.fetch = async (url, init) => {
    const body = JSON.parse(init.body);
    calls.push({ url: String(url), method: init.method, headers: init.headers, body });
    return new Response(JSON.stringify([{
      importId: '11111111-1111-4111-8111-111111111111',
      assetId: '22222222-2222-4222-8222-222222222222',
      selectionId: body.selectionId ?? null,
      name: 'clip.mp4',
      kind: 'video',
      bytesRead: 0,
      preview: false,
      retryable: false,
      status: 'preparing',
    }]), { status: 200, headers: { 'content-type': 'application/json' } });
  };
  const project = '33333333-3333-4333-8333-333333333333';
  const session = '44444444-4444-4444-8444-444444444444';
  const selectionId = '55555555-5555-4555-8555-555555555555';
  const withId = await host.importLinked({ project, session, expectedKind: 'video', selectionId }, ['/tmp/a.mp4']);
  assert.equal(calls[0].url, `${host.url}/api/creation/projects/${project}/linked-imports`);
  assert.equal(calls[0].method, 'POST');
  assert.equal(calls[0].headers['X-OpenDirector-Session'], session);
  assert.ok(calls[0].headers['X-OpenDirector-Media']);
  assert.deepEqual(calls[0].body, { files: ['/tmp/a.mp4'], expectedKind: 'video', selectionId });
  assert.equal(withId.tasks[0].selectionId, selectionId);
  const withoutId = await host.importLinked({ project, session }, ['/tmp/b.mp4']);
  assert.equal('selectionId' in calls[1].body, false);
  assert.equal(withoutId.tasks[0].selectionId, null);
});
