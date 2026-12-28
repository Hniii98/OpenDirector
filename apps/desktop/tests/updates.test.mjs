import assert from "node:assert/strict";
import { mkdtemp, readFile, rm, symlink, truncate, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { createUpdates } from "../src/updates.mjs";
import { createServer } from "node:http";
import { compareVersions } from "../src/releases.mjs";
import { fetchReleases, selectRelease } from "../src/update-feed.mjs";
import releaseFixtures from "./releases.json" with { type: 'json' };

// Updates
const hour = 3_600_000;
const releases = 'https://github.com/ThinkFlowLab/OpenDirector/releases';

function feed(mac = true) {
  return Response.json(['0.1.8', '0.1.7'].map(version => {
    const name = 'OpenDirector-v' + version + '-mac-arm64-adhoc.dmg';
    return {
      tag_name: 'v' + version, draft: false, prerelease: false, body: 'Notes ' + version,
      html_url: releases + '/tag/v' + version,
      assets: mac || version === '0.1.7' ? [{
        name, state: 'uploaded', size: 100, browser_download_url: releases + '/download/v' + version + '/' + name,
      }] : [],
    };
  }), { headers: { ETag: '"feed"' } });
}

async function setup(t) {
  const directory = await mkdtemp(join(tmpdir(), 'od-updates-'));
  const events = [];
  const requests = t.mock.method(globalThis, 'fetch', async () => feed()).mock;
  const clock = t.mock.timers;
  clock.enable({ apis: ['Date', 'setTimeout'], now: Date.UTC(2026, 8, 1) });
  let app;
  t.after(async () => {
    app.stop();
    await rm(directory, { recursive: true, force: true });
  });
  async function launch(options = {}) {
    app?.stop();
    app = createUpdates({
      directory, current: '0.1.5', packaged: true, platform: 'darwin', arch: 'arm64',
      notify: value => events.push(value), log: () => {}, ...options,
    });
    await app.start();
    return app;
  }
  return { launch, clock, requests, events, directory };
}

test('initial delay, shared manual check, daily cadence, restart, sleep and clock correction', async t => {
  const { launch, clock, requests, events } = await setup(t);
  const first = await launch();
  await first.start();
  clock.tick(59_999);
  await first.resume();
  assert.equal(requests.callCount(), 0);
  const gate = Promise.withResolvers();
  requests.mockImplementationOnce(() => gate.promise);
  clock.tick(1);
  const manual = first.check();
  assert.equal((await first.snapshot()).checking, true);
  gate.resolve(feed());
  const receipt = await manual;
  assert.equal(receipt.lastSuccess, Date.now());
  assert.equal(receipt.badge, true);
  assert.equal(requests.callCount(), 1);
  assert.deepEqual(events.map(e => e.checking), [true, false]);
  for (let i = 0; i < 3; i++) {
    const app = await launch();
    clock.tick(60_000);
    await app.resume();
  }
  const app = await launch();
  clock.tick(60_000 + 23 * hour);
  await app.snapshot();
  assert.equal(requests.callCount(), 1);
  clock.tick(hour);
  await app.snapshot();
  assert.equal(requests.callCount(), 2);
  await app.resume();
  clock.setTime(Date.now() + 50 * hour);
  await Promise.all([app.resume(), app.resume()]);
  assert.equal(requests.callCount(), 3);
  clock.setTime(Date.now() - 48 * hour);
  await app.resume();
  await app.resume();
  assert.equal(requests.callCount(), 4);
  app.stop();
  clock.tick(48 * hour);
  await app.resume();
  assert.equal(requests.callCount(), 4);
});

test('disabling during a check survives its completion and relaunch, development is manual only', async t => {
  const { launch, clock, requests } = await setup(t);
  const app = await launch();
  const gate = Promise.withResolvers();
  requests.mockImplementationOnce(() => gate.promise);
  clock.tick(60_000);
  const pending = app.check();
  await app.setAutomatic(false);
  gate.resolve(feed());
  assert.equal((await pending).automatic, false);
  const next = await launch();
  clock.tick(72 * hour);
  assert.equal((await next.resume()).automatic, false);
  assert.equal(requests.callCount(), 1);
  await next.check();
  await next.setAutomatic(true);
  const dev = await launch({ packaged: false });
  clock.tick(72 * hour);
  assert.equal((await dev.resume()).automatic, false);
  assert.equal(requests.callCount(), 2);
  assert.equal((await dev.check()).compatible, '0.1.8');
  assert.equal(requests.callCount(), 3);
});

test('skip only the offered package, restore notification for added package, recheck 304 after upgrade', async t => {
  const { launch, requests } = await setup(t);
  requests.mockImplementationOnce(() => feed(false));
  const app = await launch();
  const old = await app.check();
  assert.equal(old.latest, '0.1.8');
  assert.equal(old.compatible, '0.1.7');
  assert.equal(old.notes, 'Notes 0.1.7');
  assert.equal('download' in old, false);
  assert.equal('release' in old, false);
  assert.equal(app.target('release', old.latest), releases + '/tag/v0.1.8');
  assert.equal(app.target('download', old.compatible), releases + '/download/v0.1.7/OpenDirector-v0.1.7-mac-arm64-adhoc.dmg');
  assert.equal(app.target('download', old.latest), null);
  assert.equal(app.target('https://evil.test/', '0.1.7'), null);
  assert.equal((await app.skip(old.latest)).badge, true);
  assert.equal((await app.skip(old.compatible)).badge, false);
  const next = await launch();
  assert.equal((await next.snapshot()).badge, false);
  requests.mockImplementationOnce(() => feed(false));
  const manual = await next.check();
  assert.equal(manual.status, 'available');
  assert.equal(manual.badge, false);
  const newer = await next.check();
  assert.equal(newer.badge, true);
  assert.equal(newer.compatible, '0.1.8');
  assert.equal(next.target('download', old.compatible), null);
  const upgraded = await launch({ current: '0.1.8' });
  assert.equal((await upgraded.snapshot()).badge, false);
  assert.equal((await upgraded.check()).status, 'current');
  assert.equal(new Headers(requests.calls.at(-1).arguments[1].headers).has('if-none-match'), false);
  requests.mockImplementationOnce(() => new Response(null, { status: 304 }));
  const current = await upgraded.check();
  assert.equal(current.status, 'current');
  assert.equal(current.skipped, null);
  assert.equal(upgraded.target('download', current.latest), null);
  assert.equal(new Headers(requests.calls.at(-1).arguments[1].headers).get('if-none-match'), '"feed"');
});

test('corrupt cache cannot forge a badge or invalidate the opt-out', async t => {
  const { directory, launch, requests } = await setup(t);
  const app = await launch();
  await app.check();
  await app.setAutomatic(false);
  const path = join(directory, 'update-cache.json');
  const modified = (await readFile(path, 'utf8')).replaceAll('0.1.8', '9.9.9');
  for (const value of [modified, '{']) {
    await writeFile(path, value);
    const next = await launch();
    const state = await next.snapshot();
    assert.equal(state.automatic, false);
    assert.equal(state.status, 'idle');
    assert.equal(state.badge, false);
    assert.equal((await next.check()).compatible, '0.1.8');
    assert.equal(new Headers(requests.calls.at(-1).arguments[1].headers).has('if-none-match'), false);
  }
});

test('backoff survives relaunch, manual retry observes server limit and preserves successful timestamp', async t => {
  const { launch, clock, requests } = await setup(t);
  const app = await launch();
  requests.mockImplementationOnce(() => { throw new TypeError('offline'); });
  clock.tick(60_000);
  assert.equal((await app.resume()).error, 'network');
  const next = await launch();
  clock.tick(60_000);
  assert.equal((await next.resume()).lastSuccess, null);
  assert.equal(requests.callCount(), 1);
  requests.mockImplementationOnce(() => new Response(null, { status: 503 }));
  clock.tick(hour);
  assert.equal((await next.resume()).error, 'server');
  clock.tick(hour);
  await next.resume();
  assert.equal(requests.callCount(), 2);
  clock.tick(hour);
  const success = await next.resume();
  assert.equal(success.error, null);
  assert.equal(requests.callCount(), 3);
  clock.tick(hour);
  requests.mockImplementationOnce(() => new Response(null, { status: 429, headers: { 'Retry-After': '7200' } }));
  assert.equal((await next.check()).error, 'limited');
  const restarted = await launch();
  clock.tick(hour);
  const limited = await restarted.check();
  assert.equal(limited.lastSuccess, success.lastSuccess);
  assert.equal(limited.retryAt, Date.now() + hour);
  assert.equal(requests.callCount(), 4);
  clock.tick(hour);
  assert.equal((await restarted.check()).error, null);
  assert.equal(requests.callCount(), 5);
});

test('clock rollback during a retry window neither drops the limit nor stalls checks', async t => {
  const { launch, requests, clock } = await setup(t);
  const app = await launch();
  requests.mockImplementationOnce(() => new Response(null, { status: 403, headers: {
    'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': String((Date.now() + hour) / 1000),
  } }));
  await app.check();
  clock.setTime(Date.now() - 48 * hour);
  const limit = await app.check();
  assert.equal(limit.retryAt, Date.now() + hour);
  assert.equal(requests.callCount(), 1);
  clock.tick(hour);
  assert.equal((await app.check()).status, 'available');
  assert.equal(requests.callCount(), 2);
});

test('unreadable preferences default to no automatic traffic until explicitly enabled', async t => {
  const { launch, requests, clock, directory } = await setup(t);
  await writeFile(join(directory, 'update-preferences.json'), '{"automatic":"false"}');
  const app = await launch();
  clock.tick(60_000);
  const result = await app.resume();
  assert.equal(result.error, 'storage');
  assert.equal(result.automatic, false);
  assert.equal(requests.callCount(), 0);
  await app.setAutomatic(true);
  const next = await launch();
  clock.tick(60_000);
  assert.equal((await next.resume()).badge, true);
  assert.equal(requests.callCount(), 1);
});

test('disk history restores the offer but only live responses can supply request headers', async t => {
  const { directory, launch, requests } = await setup(t);
  await (await launch()).check();
  const path = join(directory, 'update-cache.json');
  const { digest, ...history } = JSON.parse(await readFile(path, 'utf8'));
  history.cache[0].etag = '"local-only"';
  const checksum = createHash('sha256').update(JSON.stringify(history)).digest('hex');
  await writeFile(path, JSON.stringify({ ...history, digest: checksum }));
  const next = await launch();
  assert.equal((await next.snapshot()).badge, true);
  requests.mockImplementationOnce(() => new Response(null, { status: 304 }));
  assert.equal((await next.check()).status, 'available');
  requests.mockImplementationOnce(() => new Response(null, { status: 304 }));
  assert.equal((await next.check()).status, 'available');
  const validators = requests.calls.map(call => new Headers(call.arguments[1].headers).get('if-none-match'));
  assert.deepEqual(validators, [null, null, null, '"feed"']);
  assert.equal(JSON.parse(await readFile(path, 'utf8')).cache[0].etag, null);
});

test('linked preferences cannot opt in to network checks', { skip: process.platform === 'win32' }, async t => {
  const { directory, launch, requests } = await setup(t);
  const target = join(directory, 'other.json');
  await writeFile(target, JSON.stringify({ automatic: true, skipped: null }));
  await symlink(target, join(directory, 'update-preferences.json'));
  const app = await launch();
  assert.equal((await app.snapshot()).error, 'storage');
  assert.equal((await app.snapshot()).automatic, false);
  assert.equal(requests.callCount(), 0);
});

test('oversized preferences are rejected before parsing', async t => {
  const { directory, launch } = await setup(t);
  const file = join(directory, 'update-preferences.json');
  await writeFile(file, '{}');
  await truncate(file, 16 * 1024 * 1024 + 1);
  const state = await (await launch()).snapshot();
  assert.equal(state.error, 'storage');
  assert.equal(state.automatic, false);
});

// Update feed
const [both, previous] = releaseFixtures;
const windows = { ...both, assets: both.assets.slice(1), body: 'Windows' };
const mac = (cache, current = '0.1.5') => selectRelease(cache, current, 'darwin', 'arm64');
const sample = entries => fetchReleases(null, { fetchImpl: () => Response.json(entries) });

test('orders numeric components without a downgrade across major or minor versions', async () => {
  for (const [a, b] of [['0.1.10', '0.1.9'], ['2.0.0', '1.9.0'], ['1.10.0', '1.9.9']]) {
    assert.ok(compareVersions(a, b) > 0);
    assert.ok(compareVersions(b, a) < 0);
  }
  const tag_name = 'v1.0.' + '9'.repeat(65536);
  const html_url = 'https://github.com/ThinkFlowLab/OpenDirector/releases/tag/' + tag_name;
  const oversized = await sample([{ ...both, tag_name, html_url }]);
  assert.throws(() => mac(oversized), { code: 'invalid' });
  const cache = await sample([previous, both]);
  for (const current of ['0.1.8', '1.0.0']) {
    assert.equal(mac(cache, current).status, 'current');
    assert.equal(mac(cache, current).download, null);
  }
});

test('excludes previews, drafts and malformed tags even when they have both packages', async () => {
  const cache = await sample([
    { ...both, draft: true }, { ...both, prerelease: true }, previous,
    ...['v1.2.0-desktop-test.1', 'v01.2.3', 'v1.0', '1.0.0', 'v5.0.0-rc', 'v2.0.0+meta']
      .map(tag_name => ({ ...both, tag_name })),
  ]);
  assert.equal(mac(cache).latest, '0.1.7');
  assert.equal(mac(cache).download, previous.assets[0].browser_download_url);
});

test('only exact official uploaded packages for this release and architecture qualify', async () => {
  const asset = both.assets[0];
  const url = asset.browser_download_url;
  for (const patch of [
    { state: 'starter' }, { size: 0 }, { size: -1 }, { name: previous.assets[0].name },
    { name: asset.name.replace('arm64', 'x64') }, { name: asset.name + '.sha256' },
    ...[url.replace('https:', 'http:'), url.replace('github.com', 'github.com@evil.org'),
      url.replace('ThinkFlowLab', 'FayeSpica'), url.replace('/v0.1.8/', '/v0.1.7/'),
      url + '?x=1', url + '#tag', url + '.sha256', 'file:///tmp/installer',
    ].map(browser_download_url => ({ browser_download_url })),
  ]) {
    const state = mac(await sample([{ ...both, assets: [{ ...asset, ...patch }] }]));
    assert.equal(state.status, 'pending', JSON.stringify(patch));
    assert.equal(state.download, null);
  }
  const cache = await sample(releaseFixtures);
  for (const [os, arch] of [['darwin', 'x64'], ['linux', 'x64']]) {
    assert.equal(selectRelease(cache, '0.1.5', os, arch).status, 'pending');
  }
  assert.equal(selectRelease(cache, '0.1.5', 'win32', 'x64').download, both.assets[2].browser_download_url);
  assert.equal(selectRelease(cache, '0.1.5', 'win32', 'arm64').download, both.assets[4].browser_download_url);
  const x64Only = await sample([{ ...both, assets: both.assets.slice(0, 4) }]);
  assert.equal(selectRelease(x64Only, '0.1.5', 'win32', 'arm64').status, 'pending');
  const foreign = await sample([{ ...both, html_url: 'https://evil.org' }]);
  assert.throws(() => mac(foreign), { code: 'invalid' });
});

async function fixture(t, handler) {
  const requests = [];
  const server = createServer((req, res) => {
    requests.push([req.url, req.headers['if-none-match']]);
    handler(req, res, requests.length);
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  t.after(() => { server.close(); server.closeAllConnections(); });
  const fetchImpl = (url, options) => {
    const { origin, pathname, search } = new URL(url);
    assert.equal(origin, 'https://api.github.com');
    assert.equal(pathname, '/repos/ThinkFlowLab/OpenDirector/releases');
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.deepEqual(Object.keys(options.headers).filter(k => !['Accept', 'User-Agent', 'If-None-Match'].includes(k)), []);
    return fetch(`http://127.0.0.1:${server.address().port}${pathname}${search}`, options);
  };
  return { requests, read: (cache, timeout) => fetchReleases(cache, { fetchImpl, timeout }) };
}

test('304 on the first page does not mask a later installer or reuse the old running version', async t => {
  let updated = false;
  const { read, requests } = await fixture(t, (req, res) => {
    const first = req.url.endsWith('page=1');
    const tag = first ? 'W/"first"' : updated ? '"new"' : '"old"';
    if (req.headers['if-none-match'] === tag) return res.writeHead(304).end();
    if (first) res.setHeader('Link', '<https://untrusted.example>; rel="next"');
    const entries = first ? [windows] : [{ ...previous, body: 'Mac', assets: updated ? previous.assets : [] }];
    res.writeHead(200, { ETag: tag }).end(JSON.stringify(entries));
  });
  const initial = await read();
  assert.equal(mac(initial).status, 'pending');
  updated = true;
  const cache = await read(JSON.parse(JSON.stringify(initial)));
  assert.deepEqual(mac(cache), {
    latest: '0.1.8', compatible: '0.1.7', release: both.html_url, status: 'available',
    notes: 'Mac', download: previous.assets[0].browser_download_url,
  });
  const win = selectRelease(cache, '0.1.5', 'win32', 'x64');
  assert.equal(win.download, both.assets[2].browser_download_url);
  assert.equal(win.notes, 'Windows');
  const fresh = await read(cache);
  assert.equal(mac(fresh, '0.1.7').status, 'pending');
  assert.equal(mac(fresh, '0.1.8').status, 'current');
  const path = '/repos/ThinkFlowLab/OpenDirector/releases?per_page=100&page=';
  assert.deepEqual(requests, [
    [path + 1, undefined], [path + 2, undefined], [path + 1, 'W/"first"'],
    [path + 2, '"old"'], [path + 1, 'W/"first"'], [path + 2, '"new"'],
  ]);
});

test('an unusable cache never sends a validator and retries a lone 304 once', async t => {
  const { read, requests } = await fixture(t, (_, res, count) => {
    if (count % 2) return res.writeHead(304).end();
    res.writeHead(200, { ETag: '"valid"' }).end(JSON.stringify(releaseFixtures));
  });
  const cache = await read();
  cache[0].entries = null;
  assert.throws(() => mac(cache), { code: 'invalid' });
  assert.equal(mac(await read(cache)).status, 'available');
  assert.deepEqual(requests.map(([, tag]) => tag), Array(4).fill(undefined));
});

test('reports transport, server, timeout and parsing failures separately and honors retry headers', async t => {
  const reset = Math.ceil(Date.now() / 1000) + 120;
  const { read } = await fixture(t, (req, res, count) => {
    switch (count) {
      case 1: return res.writeHead(403, { 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': reset }).end();
      case 2: return res.writeHead(429, { 'Retry-After': '90' }).end();
      case 3: return res.writeHead(503, { 'Retry-After': new Date(reset * 1000).toUTCString() }).end();
      case 4: return res.end('not json');
      case 5: return res.end('[{}]');
      case 6: return req.socket.destroy();
      default: return;
    }
  });
  await assert.rejects(read(), { code: 'limited', retryAt: reset * 1000 });
  const before = Date.now();
  await assert.rejects(read(), err => err.code === 'limited' && err.retryAt >= before + 90_000);
  await assert.rejects(read(), { code: 'server', retryAt: reset * 1000 });
  await assert.rejects(read(), { code: 'invalid' });
  await assert.rejects(read(), { code: 'invalid' });
  await assert.rejects(read(), { code: 'network' });
  await assert.rejects(read(null, 50), { code: 'timeout' });
  const empty = await sample([]);
  assert.throws(() => mac(empty), { code: 'invalid' });
});

test('an oversized response cannot replace a good cache', async () => {
  const cache = await sample(releaseFixtures);
  const oversized = new Response(new Uint8Array(16 * 1024 * 1024 + 1));
  await assert.rejects(fetchReleases(cache, { fetchImpl: () => oversized }), { code: 'invalid' });
  assert.equal(mac(cache).compatible, '0.1.8');
});
