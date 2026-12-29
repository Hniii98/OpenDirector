import { spawn } from 'node:child_process';
import { createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { createInterface } from 'node:readline';
import { z } from 'zod';

export const eventSchema = z.discriminatedUnion('type', [
  z.object({ type: z.literal('starting'), version: z.literal(1) }),
  z.object({ type: z.literal('ready'), version: z.literal(1), url: z.url().refine(value => {
    const url = new URL(value);
    return url.protocol === 'http:' && url.hostname === '127.0.0.1' && url.port !== '' &&
      url.pathname === '/' && !url.username && !url.password && !url.search && !url.hash;
  }), runtime: z.record(z.string(), z.string()), workspace: z.string().min(1).nullable(),
    migrationAvailable: z.boolean().default(false) }),
  z.object({ type: z.literal('fatal'), version: z.literal(1), message: z.string() }),
  z.object({ type: z.literal('inspection'), requestId: z.number().int().positive(),
    imports: z.number().int().nonnegative().optional(),
    agents: z.number().int().nonnegative(), generations: z.number().int().nonnegative(), tools: z.number().int().nonnegative() }),
  z.object({ type: z.literal('updates'), requestId: z.number().int().positive(),
    action: z.enum(['snapshot', 'check', 'automatic', 'skip']), value: z.union([z.boolean(), z.string().max(64), z.null()]) }),
  z.object({ type: z.literal('media-pick'), requestId: z.number().int().positive(),
    action: z.enum(['select', 'relink', 'folder']) }),
  z.object({ type: z.literal('media-confirm'), requestId: z.number().int().positive(),
    scope: z.record(z.string(), z.unknown()) }),
  z.object({ type: z.literal('shutdown-complete') }),
]);

export function startupDeadline(expire, platform = process.platform) {
  const started = Date.now();
  const limit = platform === 'win32' ? 120_000 : 60_000;
  let waitingForPython = true;
  let timer = setTimeout(() => {
    waitingForPython = false;
    expire();
  }, limit);
  return {
    starting() {
      if (!waitingForPython) return;
      waitingForPython = false;
      if (platform === 'win32' && Date.now() - started > limit - 60_000) {
        clearTimeout(timer);
        timer = setTimeout(expire, 60_000);
      }
    },
    close() {
      waitingForPython = false;
      clearTimeout(timer);
    },
  };
}

export class Host {
  url;
  #migrationToken = randomBytes(32).toString('hex');
  #mediaToken = randomBytes(32).toString('hex');
  pending = new Map();
  nextId = 0;
  stopping = false;
  shutdownComplete = false;

  constructor({ python, env, directory, log, onExit, port, updates, mediaProfile, confirmMedia, pickMedia }) {
    this.child = spawn(python, ['-I', '-B', '-X', 'utf8', '-m', 'opendirector_api.desktop'], {
      cwd: directory, env, stdio: ['pipe', 'pipe', 'pipe'], windowsHide: true,
    });
    this.child.stderr.pipe(log, { end: false });
    this.closed = new Promise(resolve => this.child.once('close', resolve));
    this.ready = new Promise((resolve, reject) => {
      const deadline = startupDeadline(() => reject(new Error('Host startup timed out')));
      const input = createInterface({ input: this.child.stdout });
      input.on('line', line => {
        try {
          if (line.length > 65536) throw new Error('Host message exceeds the control limit');
          const event = eventSchema.parse(JSON.parse(line));
          if (event.type === 'starting') {
            deadline.starting();
          } else if (event.type === 'ready') {
            this.url = event.url;
            deadline.close();
            resolve(event);
          } else if (event.type === 'fatal') {
            deadline.close();
            reject(new Error(event.message));
          } else if (event.type === 'shutdown-complete') {
            this.shutdownComplete = true;
          } else if (event.type === 'updates') {
            this.#replyUpdates(updates, event).catch(() => log.write('Update request failed\n'));
          } else if (event.type === 'media-pick') {
            Promise.resolve().then(() => pickMedia(event.action)).catch(() => null).then(files => {
              const reply = { type: 'media-selection', requestId: event.requestId, files };
              if (Buffer.byteLength(JSON.stringify(reply)) > 65530) reply.files = null;
              if (this.child.stdin.writable) this.child.stdin.write(JSON.stringify(reply) + '\n');
            });
          } else if (event.type === 'media-confirm') {
            Promise.resolve().then(() => confirmMedia?.(event.scope)).catch(() => false).then(confirmed => {
              if (this.child.stdin.writable) this.child.stdin.write(JSON.stringify({
                type: 'media-result', requestId: event.requestId, confirmed: confirmed === true,
              }) + '\n');
            });
          } else if (event.type === 'inspection') {
            this.pending.get(event.requestId)?.(event);
            this.pending.delete(event.requestId);
          }
        } catch (error) {
          deadline.close();
          reject(error);
          this.child.kill();
        }
      });
      this.child.once('error', error => { deadline.close(); reject(error); });
      this.child.once('close', code => {
        deadline.close();
        reject(new Error(`Host exited (${code})`));
        for (const resolve of this.pending.values()) resolve(null);
        this.pending.clear();
        if (this.url && !this.stopping) onExit(code);
      });
    });
    this.child.stdin.on('error', () => {}); // Exit is reported by the child close event.
    const init = { type: 'initialize', version: 1, port, migrationToken: this.#migrationToken };
    if (mediaProfile) Object.assign(init, { mediaProfile, mediaToken: this.#mediaToken });
    this.child.stdin.write(JSON.stringify(init) + '\n');
  }

  async #replyUpdates(updates, { action, value, requestId }) {
    const snapshot = await (action === 'automatic' ? updates.setAutomatic(value) : updates[action](value));
    if (this.stopping || !this.child.stdin.writable) return;
    const { latest, compatible } = snapshot;
    const reply = {
      ...snapshot, notes: snapshot.notes.slice(0, 8192).toWellFormed(), installation: 'desktop', upgradeMethod: 'download',
      releaseUrl: latest ? updates.target('release', latest) : updates.target('releases'),
      downloadUrl: updates.target('download', compatible),
    };
    this.child.stdin.write(JSON.stringify({ type: 'update-result', requestId, snapshot: reply }) + '\n');
  }

  async migration(endpoint = '', payload) {
    const response = await fetch(this.url + '/api/desktop/legacy-migration' + endpoint, {
      method: payload ? 'POST' : 'GET',
      headers: { 'X-OpenDirector-Request': '1', 'X-OpenDirector-Migration': this.#migrationToken,
        'Content-Type': 'application/json' },
      ...(payload ? { body: JSON.stringify(payload) } : {}),
      redirect: 'error', signal: AbortSignal.timeout(30_000),
    });
    if (!response.ok) throw new Error('Desktop Host rejected a migration request');
    return response.json();
  }

  async importLinked(request, files) {
    const result = await this.#sendSelection(request, 'linked-imports', {
      files, expectedKind: request.expectedKind,
      ...(request.selectionId ? { selectionId: request.selectionId } : {}),
    });
    return Array.isArray(result) ? { tasks: result } : result;
  }

  relink({ project, session, ...target }, candidate) {
    if (target.targets) {
      return this.#sendSelection({ project, session }, 'linked-media/relink-folder', { ...target, folder: candidate });
    }
    return this.#sendSelection({ project, session }, 'linked-media/relink', { ...target, candidate });
  }

  mediaDisclosure({ project, session, command }, confirmed) {
    return this.#sendSelection({ project, session }, 'linked-media/disclosure', { command, confirmed });
  }

  archive(request, action, path, payload) {
    return this.#sendSelection(request, 'canvas-archives/' + action, { ...payload, path }, true);
  }

  async #sendSelection({ project, session, locale }, operation, body, streaming = false) {
    try {
      const response = await fetch(this.url + '/api/creation/projects/' + project + '/' + operation, {
        method: 'POST', redirect: 'error', signal: streaming ? undefined : AbortSignal.timeout(30_000),
        headers: { 'Content-Type': 'application/json', 'X-OpenDirector-Request': '1',
          ...(locale && { 'Accept-Language': locale }),
          'X-OpenDirector-Session': session, 'X-OpenDirector-Media': this.#mediaToken },
        body: JSON.stringify(body),
      });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        return { errorCode: error.code ?? 'storage_unavailable', ...(streaming && { message: error.detail }) };
      }
      return await response.json();
    } catch {
      return { errorCode: 'storage_unavailable' };
    }
  }

  registerSession(sessionId) {
    this.child.stdin.write(JSON.stringify({ type: 'session', sessionId }) + '\n');
  }

  async inspect() {
    if (!this.url || this.child.exitCode !== null) return null;
    const requestId = ++this.nextId;
    return new Promise(resolve => {
      const timeout = setTimeout(() => { this.pending.delete(requestId); resolve(null); }, 2000);
      this.pending.set(requestId, event => { clearTimeout(timeout); resolve(event); });
      this.child.stdin.write(JSON.stringify({ type: 'inspect', requestId }) + '\n');
    });
  }

  async stop() {
    this.stopping = true;
    if (this.child.exitCode !== null) return;
    this.child.stdin.end(JSON.stringify({ type: 'shutdown', requestId: ++this.nextId }) + '\n');
    const timeout = setTimeout(() => this.child.kill('SIGKILL'), 20_000);
    try {
      const code = await this.closed;
      return code === 0 && this.shutdownComplete;
    } finally { clearTimeout(timeout); }
  }
}

export function ownedURL(value) {
  const url = URL.parse(value);
  return url?.protocol === 'opendirector:' && url.hostname === 'app' && !url.port && !url.username && !url.password;
}

const PLAYBACK_PREFIX = '/_video/';
const uuid = z.uuid();
const playableTypes = new Set(['video/mp4', 'video/webm', 'video/quicktime', 'video/x-matroska',
  'audio/mpeg', 'audio/mp4', 'audio/wav', 'audio/flac', 'audio/ogg', 'audio/webm']);
const imageTypes = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif', 'image/heif']);

export function formatMediaDisclosure(scope) {
  const destinations = (scope?.inputs ? [scope] : Object.values(scope ?? {}))
    .filter(entry => entry && !entry.local && Array.isArray(entry.inputs));
  if (!destinations.length) return null;
  const clean = value => value.replace(/[\r\n\t]/g, ' ');
  const formatDest = ({ provider, storage }) => {
    if (typeof provider?.url !== 'string' || typeof provider?.modelId !== 'string' || !provider.modelId.trim()) return null;
    let parsed;
    try { parsed = new URL(provider.url); } catch { return null; }
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    const region = typeof storage?.region === 'string' && storage.region ? ' (' + clean(storage.region) + ')' : '';
    const bucket = typeof storage?.bucket === 'string' && storage.bucket ? ' · ' + clean(storage.bucket) + region : '';
    return parsed.origin + ' · ' + clean(provider.modelId) + bucket;
  };
  const blocks = [];
  for (const entry of destinations) {
    const primary = formatDest(entry);
    if (!primary) return null;
    let helper = '';
    if (entry.helper) {
      const target = formatDest(entry.helper);
      if (!target) return null;
      helper = '\n+ ' + target;
    }
    if (!entry.inputs.every(asset => typeof asset?.name === 'string')) return null;
    const names = entry.inputs.map(asset => clean(asset.name)).join(', ');
    blocks.push(primary + helper + '\n' + names);
  }
  return blocks.join('\n\n');
}

export function videoPlayback() {
  const key = randomBytes(32);
  const sign = path => createHmac('sha256', key).update(path).digest();
  const owners = new Map();
  return {
    issueImport(project, session, task, previewId) {
      if (![project, session, task, previewId].every(value => uuid.safeParse(value).success)) return;
      const path = `${PLAYBACK_PREFIX}${project}/import/${task}.${previewId}`;
      const signature = sign(path + '/' + session).toString('hex');
      owners.set(signature, session);
      return `opendirector://app${path}/${signature}`;
    },
    release(session) {
      for (const [token, owner] of owners) if (session === owner) owners.delete(token);
    },
    clear() {
      owners.clear();
    },
    issue(project, asset, revision) {
      if (!uuid.safeParse(project).success || !uuid.safeParse(asset).success ||
          !Number.isSafeInteger(revision) || revision < 1) return;
      const path = `${PLAYBACK_PREFIX}${project}/${asset}/${revision}`;
      return `opendirector://app${path}/${sign(path).toString('hex')}`;
    },
    resolve(url) {
      if (url.search || url.hash) return;
      const [project, asset, revision, token, extra] = url.pathname.slice(PLAYBACK_PREFIX.length).split('/');
      if (extra !== undefined || !/^[0-9a-f]{64}$/.test(token ?? '')) return;
      if (asset === 'import') {
        const session = owners.get(token);
        if (!session || !timingSafeEqual(sign(url.pathname.slice(0, -65) + '/' + session), Buffer.from(token, 'hex'))) return;
        const [task, previewId] = revision.split('.');
        return { session, path: `/api/creation/projects/${project}/linked-imports/${task}/content?previewId=${previewId}` };
      }
      if (!timingSafeEqual(sign(url.pathname.slice(0, -65)), Buffer.from(token, 'hex'))) return;
      return `/api/creation/projects/${project}/assets/${asset}/content?revision=${revision}`;
    },
  };
}

export async function proxyRequest(request, host, fetcher, playback) {
  if (!ownedURL(request.url) || !host.url) return new Response(null, { status: 403 });
  const incoming = new URL(request.url);
  const video = incoming.pathname.startsWith(PLAYBACK_PREFIX);
  let importSession;
  let path = incoming.pathname + incoming.search;
  if (video) {
    const origin = request.headers.get('origin');
    if (request.method !== 'GET' || (origin && origin !== 'opendirector://app')) return new Response(null, { status: 403 });
    const resolved = playback?.resolve(incoming);
    if (typeof resolved === 'object') importSession = resolved.session;
    path = importSession ? resolved.path : resolved;
    if (!path) return new Response(null, { status: 403 });
  }
  const target = new URL(path, host.url);
  if (target.origin !== new URL(host.url).origin) return new Response(null, { status: 403 });
  const headers = new Headers(request.headers);
  for (const name of ['host', 'origin', 'cookie', 'authorization', 'connection', 'content-length', 'x-opendirector-media']) headers.delete(name);
  if (video) {
    headers.set('X-OpenDirector-Request', '1');
    headers.set('Accept-Encoding', 'identity');
    if (importSession) headers.set('X-OpenDirector-Session', importSession);
  }
  const upload = request.method === 'PUT' && /^\/api\/creation\/projects\/[^/]+\/uploads\/[^/]+$/.test(incoming.pathname);
  const sessionRelease = request.method === 'DELETE' && /^\/api\/creation\/sessions\/[^/]+$/.test(incoming.pathname);
  const options = {
    method: request.method, headers, redirect: 'manual', credentials: 'omit', cache: 'no-store',
    ...(sessionRelease ? {} : { signal: request.signal }),
  };
  if (request.body) {
    if (upload) {
      options.body = request.body;
      options.duplex = 'half';
    } else {
      options.body = await request.arrayBuffer();
    }
  }
  const response = await fetcher(target.href, options);
  if (sessionRelease && response.ok) playback?.release(incoming.pathname.split('/').at(-1));
  if (response.status >= 300 && response.status < 400 && response.status !== 304) return new Response(null, { status: 502 });
  const outgoing = new Headers(response.headers);
  for (const name of ['connection', 'transfer-encoding', 'keep-alive', 'set-cookie', 'content-encoding', 'content-length']) outgoing.delete(name);
  if (video) {
    const encoded = response.headers.get('content-encoding');
    const length = response.headers.get('content-length') ??
      (importSession ? response.headers.get('x-opendirector-preview-length') : null);
    outgoing.delete('x-opendirector-preview-length');
    const type = response.headers.get('content-type');
    const media = playableTypes.has(type) || (importSession && imageTypes.has(type));
    const full = response.status === 200;
    const partial = response.status === 206 && response.headers.has('content-range');
    if ((!full && !partial) || !media || (encoded && encoded !== 'identity') || !/^\d+$/.test(length ?? '')) {
      void response.body?.cancel().catch(() => {});
      const range = outgoing.get('content-range');
      return new Response(null, {
        status: response.ok ? 502 : response.status,
        headers: response.status === 416 && range ? { 'Content-Range': range } : undefined,
      });
    }
    outgoing.set('Content-Length', length);
    outgoing.set('Cross-Origin-Resource-Policy', 'same-origin');
    outgoing.set('X-Content-Type-Options', 'nosniff');
  }
  outgoing.set('Cache-Control', 'no-store');
  outgoing.set('Content-Security-Policy', "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob: data:; font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-src 'none'");
  return new Response(response.body, { status: response.status, statusText: response.statusText, headers: outgoing });
}
