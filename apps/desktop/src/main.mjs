import { z } from 'zod';
import { app, BrowserWindow, dialog, ipcMain, Menu, net, powerMonitor, protocol, session, shell, nativeTheme } from 'electron';
import { createWriteStream, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { homedir } from 'node:os';
import { migrationWizard } from './migration-wizard.mjs';
import { migrationMessages } from './migration-locale.mjs';
import { createUpdates } from './updates.mjs';
import { Host, ownedURL, proxyRequest, videoPlayback } from './host.mjs';
import { resolveHostEnv } from './environment.mjs';
import { messages, localeFor } from './locale.mjs';
import { commandPath } from './command.mjs';
import { showCommandGuide } from './command-guide.mjs';
import { permissionGranted } from './permissions.mjs';

app.setName('OpenDirector');
const desktopChrome = ['darwin', 'win32'].includes(process.platform);
const captionHeight = 48;
const here = dirname(fileURLToPath(import.meta.url));
const runtime = app.isPackaged ? join(process.resourcesPath, 'runtime') : join(here, '..', 'runtime');
const isolated = process.env.OPENDIRECTOR_DESKTOP_DATA;
if (isolated) app.setPath('userData', isolated);
protocol.registerSchemesAsPrivileged([{ scheme: 'opendirector', privileges: {
  standard: true, secure: true, supportFetchAPI: true, stream: true, corsEnabled: true,
} }]);
let host;
const playback = videoPlayback();
let window;
let migration;
let workspace;
let migrationAvailable = false;
let preferredLegacyProject;
let managingCommand = false;
let exporting = false;
let quitting = false;
let quitPending = false;
let locale = localeFor(app.getLocale());
const text = () => messages[locale];
const userData = app.getPath('userData');
const logs = join(userData, 'logs');
const deferredMigration = join(userData, 'legacy-migration-deferred');
let migrationDeferred = false;
mkdirSync(logs, { recursive: true });
const logFile = join(logs, 'desktop.log');
const log = createWriteStream(logFile, { flags: 'a', mode: 0o600 });
try { locale = localeFor(readFileSync(join(userData, 'locale'), 'utf8')); }
catch (error) { if (error.code !== 'ENOENT') log.write(`Locale read failed: ${error.message}\n`); }

try { migrationDeferred = readFileSync(deferredMigration, 'utf8') === 'true'; }
catch (error) { if (error.code !== 'ENOENT') log.write('Legacy migration preference could not be read\n'); }

const updates = createUpdates({
  directory: userData, packaged: app.isPackaged, current: app.getVersion(),
  log: message => log.write(`Updates: ${message}\n`),
  notify: snapshot => {
    if (window && !window.isDestroyed()) window.webContents.send('updates:changed', snapshot);
  },
});

const quitRequest = process.argv.find(arg => arg.startsWith('--opendirector-quit='));
if (!app.requestSingleInstanceLock(quitRequest ? { quitRequest } : {}) || quitRequest) app.quit();
else {
  app.on('second-instance', (_event, _argv, _directory, data) => {
    if (!data?.quitRequest) return showMainWindow();
    if (host?.child.pid && data.quitRequest === `--opendirector-quit=${process.pid},${host.child.pid}`) app.quit();
  });
  app.on('activate', showMainWindow);
  app.whenReady().then(start).catch(fatal);
}

function liveWindow() {
  return window && !window.isDestroyed() ? window : null;
}

function showMainWindow() {
  if (quitting) return;
  const current = liveWindow();
  current?.show();
  current?.focus();
}

function destroyMainWindow() {
  liveWindow()?.destroy();
}

function trusted(event) {
  const current = liveWindow();
  return !!current && event.sender === current.webContents && event.senderFrame === current.webContents.mainFrame && ownedURL(event.senderFrame.url);
}
ipcMain.on('desktop:locale', (event, value) => {
  if (!trusted(event) || !['en-US', 'zh-CN'].includes(value)) return;
  locale = value;
  writeFileSync(join(userData, 'locale'), value, { mode: 0o600 });
  migration?.localize();
  menu();
});
ipcMain.on('desktop:theme', (event, value) => {
  if (trusted(event) && ['light', 'dark'].includes(value)) { nativeTheme.themeSource = value;
    if (process.platform === 'win32') window.setTitleBarOverlay(windowsCaption());
    applyBackdrop(); }
});
ipcMain.on('desktop:session', (event, value) => {
  const parsed = z.uuid().safeParse(value);
  if (trusted(event) && parsed.success) host.registerSession(parsed.data);
});
ipcMain.handle('desktop:video-playback', (event, project, asset, revision) => {
  if (trusted(event)) return playback.issue(project, asset, revision);
});
ipcMain.handle('desktop:import-preview', (event, project, sessionId, task) => {
  if (trusted(event)) return playback.issueImport(project, sessionId, task);
});
const mediaSelection = z.strictObject({
  project: z.uuid(), session: z.uuid(), expectedKind: z.enum(['image', 'audio', 'video']).optional(),
  multiple: z.boolean(),
});
async function pickMedia(action) {
  const owner = liveWindow();
  if (!owner) return [];
  const choice = await dialog.showOpenDialog(owner, {
    properties: action === 'select' ? ['openFile', 'multiSelections'] :
      [action === 'folder' ? 'openDirectory' : 'openFile'],
  });
  return choice.canceled || owner !== liveWindow() ? [] : choice.filePaths;
}
ipcMain.handle('desktop:linked-import', async (event, input, dropped) => {
  const parsed = mediaSelection.safeParse(input);
  if (!trusted(event) || !parsed.success) return;
  const request = parsed.data;
  let files = dropped;
  if (files === undefined) {
    files = await pickMedia(request.multiple ? 'select' : 'relink');
    if (!trusted(event) || !files.length) return { tasks: [] };
  }
  if (!Array.isArray(files) || !files.length || (!request.multiple && files.length !== 1) ||
      !files.every(value => typeof value === 'string')) return { errorCode: 'invalid_input' };
  return host.importLinked(request, files);
});
const relinkTarget = z.strictObject({
  operationId: z.uuid(), assetId: z.uuid(), commandId: z.uuid(),
  bindingVersion: z.number().int().positive().nullable(),
});
const relinkContext = { project: z.uuid(), session: z.uuid() };
ipcMain.handle('desktop:save-canvas', async (event, input, plan) => {
  const request = z.strictObject(relinkContext).safeParse(input);
  if (!trusted(event) || !request.success || typeof plan?.filename !== 'string' ||
      !/^[^\\/:*?"<>|]+\.canvas$/i.test(plan.filename)) return;
  const choice = await dialog.showSaveDialog(liveWindow(), {
    defaultPath: plan.filename, filters: [{ name: 'OpenDirector', extensions: ['canvas'] }],
  });
  if (!trusted(event) || choice.canceled || !choice.filePath) return { saved: false };
  return host.archive({ ...request.data, locale }, 'export', choice.filePath,
    { manifest: plan.manifest, canvas: plan.canvas, sources: plan.sources });
});
ipcMain.handle('desktop:open-canvas', async (event, input, path) => {
  const request = z.strictObject(relinkContext).safeParse(input);
  if (!trusted(event) || !request.success || typeof path !== 'string' || !/\.canvas$/i.test(path)) return;
  return host.archive({ ...request.data, locale }, 'open', path);
});
const disclosure = z.strictObject({ ...relinkContext, command: z.looseObject({
  type: z.enum(['generation.submit', 'pipeline.start', 'pipeline.resume', 'pipeline.retry', 'job.recover']),
  projectId: z.uuid(), commandId: z.uuid(),
}) });
ipcMain.handle('desktop:media-disclosure', async (event, input) => {
  const parsed = disclosure.safeParse(input);
  if (!trusted(event) || !parsed.success || input.command.projectId !== input.project) return false;
  const { scope } = await host.mediaDisclosure(parsed.data);
  if (!trusted(event) || !scope) return false;
  if (!await confirmMedia(scope) || !trusted(event)) return false;
  const grant = await host.mediaDisclosure(parsed.data, scope);
  return grant.confirmed === true;
});
async function confirmMedia(scope) {
  if (!liveWindow()) return false;
  const destinations = (scope.inputs ? [scope] : Object.values(scope)).filter(entry => !entry.local);
  if (!destinations.length) return false;
  const details = destinations.map(({ provider, inputs, storage }) => {
    const target = new URL(provider.url).origin;
    const names = inputs.map(asset => asset.name.replace(/[\r\n\t]/g, ' ')).join(', ');
    const bucket = storage?.bucket ? ' · ' + storage.bucket + ' (' + storage.region + ')' : '';
    return target + ' · ' + provider.modelId + bucket + '\n' + names;
  });
  const result = await dialog.showMessageBox(liveWindow(), {
    type: 'question', message: text().sendMedia, detail: details.join('\n\n'),
    buttons: [text().cancel, text().sendAndSubmit], defaultId: 0, cancelId: 0,
  });
  return result.response === 1;
}
const relinkSelection = z.union([
  relinkTarget.extend(relinkContext),
  z.strictObject({ ...relinkContext, targets: z.array(relinkTarget).min(1) }),
]);
ipcMain.handle('desktop:linked-relink', async (event, input) => {
  const request = relinkSelection.safeParse(input);
  if (!trusted(event) || !request.success) return;
  const files = await pickMedia('targets' in request.data ? 'folder' : 'relink');
  if (!trusted(event) || files.length !== 1) return;
  return host.relink(request.data, files[0]);
});
ipcMain.on('desktop:legacy-project', (event, value) => {
  const parsed = z.uuid().safeParse(value);
  if (trusted(event) && parsed.success) preferredLegacyProject ??= parsed.data;
});
ipcMain.on('desktop:exporting', (event, value) => {
  if (trusted(event) && typeof value === 'boolean') exporting = value;
});

function migrationAction() {
  return { label: migrationMessages[locale].title, click: () => migration?.open(),
    enabled: !!migration && migrationAvailable };
}

ipcMain.handle('updates:snapshot', event => trusted(event) && updates.snapshot());
ipcMain.handle('updates:check', event => trusted(event) && updates.check());
ipcMain.handle('updates:automatic', (event, value) =>
  trusted(event) && typeof value === 'boolean' && updates.setAutomatic(value));
ipcMain.handle('updates:skip', (event, version) =>
  trusted(event) && typeof version === 'string' && updates.skip(version));
ipcMain.handle('updates:open', async (event, kind, version) => {
  if (!trusted(event) || !['download', 'release', 'releases'].includes(kind)) return false;
  const url = updates.target(kind, version);
  if (!url) return false;
  try {
    await shell.openExternal(url);
    return true;
  } catch {
    return false;
  }
});

function checkUpdatesItem() {
  return { id: 'check-updates', label: text().checkUpdates, click: () => {
    if (!window || window.isDestroyed()) return;
    window.show();
    window.webContents.send('updates:menu');
    void updates.check();
  } };
}

function commandAction() {
  return { label: text().command, click: manageCommand };
}

function desktopActions() {
  return [
    checkUpdatesItem(),
    migrationAction(),
    commandAction(),
    { label: text().data, enabled: !!workspace, click: () => shell.openPath(workspace) },
    { label: text().logs, click: () => shell.openPath(logs) },
  ];
}

ipcMain.on('desktop:more', event => {
  if (trusted(event) && desktopChrome) Menu.buildFromTemplate(desktopActions()).popup({ window });
});

function windowsCaption() {
  const dark = nativeTheme.shouldUseDarkColors;
  return { height: captionHeight, color: dark ? '#141414' : '#f7f8fa', symbolColor: dark ? '#eceef2' : '#30343c' };
}

function menu() {
  const editing = ['undo', 'redo', 'cut', 'copy', 'paste', 'selectAll'].map(role => ({ role, label: text()[role] }));
  const view = [
    { role: 'togglefullscreen', label: text().fullscreen },
    { role: 'toggleDevTools', label: text().devtools },
  ];
  const quit = { label: text().quit, accelerator: 'CmdOrCtrl+Q', click: () => app.quit() };
  const shortcuts = [...editing, ...view, quit].map(item => ({ ...item, visible: false, acceleratorWorksWhenHidden: true }));
  if (process.platform === 'win32') {
    Menu.setApplicationMenu(Menu.buildFromTemplate(shortcuts));
    return;
  }
  const about = { role: 'about', label: text().app };
  Menu.setApplicationMenu(Menu.buildFromTemplate(process.platform === 'darwin' ? [
    { label: text().app, submenu: [about, checkUpdatesItem(), migrationAction(), commandAction(), quit, ...shortcuts.slice(0, -1)] },
  ] : [
    { label: text().app, submenu: [about, ...desktopActions(), quit] },
    { label: text().edit, submenu: editing },
    { label: text().view, submenu: view },
  ]));
}

async function manageCommand() {
  if (managingCommand) return;
  managingCommand = true;
  try {
    await showCommandGuide({
      show: options => dialog.showMessageBox(window, options),
      text: text(),
      destination: commandPath(homedir()),
      launcher: join(runtime, 'bin', process.platform === 'win32' ? 'opendirector.cmd' : 'opendirector'),
      log,
    });
  } finally {
    managingCommand = false;
  }
}

async function start() {
  void updates.start();
  powerMonitor.on('resume', updates.resume);
  app.once('will-quit', updates.stop);
  menu();
  const manifest = JSON.parse(readFileSync(join(runtime, 'manifest.json'), 'utf8'));
  if (typeof manifest.python !== 'string' || manifest.python.startsWith('/') || manifest.python.split(/[\\/]/).includes('..')) throw new Error('Invalid runtime Python path');
  if (manifest.version !== 1 || manifest.platform !== process.platform || manifest.arch !== process.arch) throw new Error('Runtime platform does not match this application');
  const hostEnv = await resolveHostEnv({ runtimeBin: join(runtime, 'bin'), log });
  hostEnv.OPENDIRECTOR_DESKTOP_USER_DATA = userData;
  host = new Host({ python: join(runtime, manifest.python), log, mediaProfile: userData, confirmMedia, pickMedia,
    env: { ...hostEnv, OPENDIRECTOR_DESKTOP_EXECUTABLE: process.execPath }, updates,
    onExit: () => { if (!quitting) void fatal(new Error(text().interrupted)); },
  });
  ({ workspace, migrationAvailable } = await host.ready);
  const ownedSession = session.fromPartition('persist:opendirector');
  ownedSession.setPermissionCheckHandler((_contents, permission, requestingOrigin) =>
    permissionGranted(permission, requestingOrigin));
  ownedSession.setPermissionRequestHandler((contents, permission, callback, details) => {
    const live = liveWindow();
    const renderer = live !== null && contents === live.webContents && details.isMainFrame;
    callback(renderer && (permission === 'fullscreen' ?
      ownedURL(details.requestingUrl) : permissionGranted(permission, details.requestingUrl)));
  });
  let projectSubscription;
  ownedSession.protocol.handle('opendirector', request => proxyRequest(request, host, async (url, options) => {
    const pathname = new URL(url).pathname;
    if (options.method === 'GET' && /^\/api\/creation\/projects\/[^/]+\/subscribe$/.test(pathname)) {
      // Chromium can leave the upstream stream open after the renderer switches projects.
      projectSubscription?.abort();
      projectSubscription = new AbortController();
      options.signal = AbortSignal.any([options.signal, projectSubscription.signal]);
    }
    // Electron net.fetch buffers request streams internally. The private Host
    // upload uses Node fetch to send the body incrementally over loopback.
    // Asset reads use it too so large response bodies reach the renderer.
    const assetMedia = options.method === 'GET' &&
      /^\/api\/creation\/projects\/[^/]+\/(?:(?:assets|linked-imports)\/[^/]+\/content|linked-media\/renders\/[^/]+\/inputs\/[^/]+)$/.test(pathname);
    return options.duplex || assetMedia ? fetch(url, options) : net.fetch(url, options);
  }, playback));
  ownedSession.on('will-download', (_event, item) => item.setSaveDialogOptions({ title: text().save }));
  window = new BrowserWindow({ width: 1440, height: 960, minWidth: 800, minHeight: 600, show: false, title: 'OpenDirector',
    ...(process.platform === 'darwin' ? { titleBarStyle: 'hiddenInset', trafficLightPosition: { x: 18, y: 18 },
      vibrancy: 'sidebar', visualEffectState: 'active', backgroundColor: '#00000000' } : {}),
    ...(process.platform === 'win32' ? { titleBarStyle: 'hidden', titleBarOverlay: windowsCaption() } : {}),
    webPreferences: { session: ownedSession, preload: join(here, 'preload.cjs'), nodeIntegration: false,
      contextIsolation: true, sandbox: true, webSecurity: true },
  });
  window.on('closed', () => {
    projectSubscription?.abort();
    window = undefined;
  });
  if (process.platform === 'win32') window.setMenuBarVisibility(false);
  if (desktopChrome) {
    const fullscreen = value => liveWindow()?.webContents.send('desktop:fullscreen', value);
    window.on('enter-full-screen', () => fullscreen(true));
    window.on('leave-full-screen', () => fullscreen(false));
    window.webContents.on('did-finish-load', () => { if (liveWindow()) fullscreen(window.isFullScreen()); });
    if (process.platform === 'darwin') {
      for (const event of ['minimize', 'hide', 'restore', 'show']) window.on(event, applyBackdrop);
    }
  }
  const traceURL = url => {
    const target = new URL(url);
    return ownedURL(url) && target.pathname === '/' && target.searchParams.has('traceProject');
  };
  window.webContents.setWindowOpenHandler(({ url }) => {
    if (traceURL(url)) {
      const trace = new BrowserWindow({
        parent: window, width: 1100, height: 760,
        webPreferences: { session: ownedSession, nodeIntegration: false,
          contextIsolation: true, sandbox: true, webSecurity: true },
      });
      if (process.platform !== 'darwin') trace.removeMenu();
      trace.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
      trace.webContents.on('will-navigate', (event, target) => {
        if (!traceURL(target)) event.preventDefault();
      });
      void trace.loadURL(url).catch(error => {
        log.write(`Trace window failed: ${error.message}\n`);
        if (!trace.isDestroyed()) trace.destroy();
      });
    } else if (new URL(url).protocol === 'https:') {
      void shell.openExternal(url);
    }
    return { action: 'deny' };
  });
  window.webContents.on('will-navigate', (event, url) => { if (!ownedURL(url)) event.preventDefault(); });
  window.webContents.on('render-process-gone', (_event, { reason, exitCode }) => {
    exporting = false;
    log.write(`Renderer exited: reason=${reason} exitCode=${exitCode}\n`);
  });
  window.on('close', event => { if (!quitting) { event.preventDefault(); window.hide(); } });
  migration = migrationWizard({
    parent: window, host, getLocale: () => locale, log,
    preferredProject: () => preferredLegacyProject,
    deferred: () => migrationDeferred,
    setDeferred: value => {
      if (value === migrationDeferred) return;
      migrationDeferred = value;
      try { writeFileSync(deferredMigration, String(value), { mode: 0o600 }); }
      catch { log.write('Legacy migration preference could not be saved\n'); }
    },
    onPublished: () => setImmediate(() => {
      liveWindow()?.webContents.send('desktop:migration-done');
    }),
    onClose: () => { if (!quitting) liveWindow()?.focus(); },
  });
  menu();
  await window.loadURL('opendirector://app/');
  if (quitting || !liveWindow()) return;
  showMainWindow();
  if (migrationAvailable && !process.argv.includes('--smoke')) {
    void migration.open({ automatic: true });
  }
  if (process.argv.includes('--smoke')) {
    try {
      const { smokeWindow } = await import('../scripts/smoke-window.mjs');
      const result = await smokeWindow({ window, host, getLocale: () => locale });
      for (const event of ['activate', 'second-instance']) {
        window.hide();
        app.emit(event);
        if (!window.isVisible()) throw new Error('Live window did not reopen on ' + event);
      }
      quitting = true;
      destroyMainWindow();
      app.emit('activate');
      app.emit('second-instance');
      result.reactivationDuringShutdown = true;
      if (!(await host.stop())) throw new Error('Host exited without confirming session cleanup');
      log.write(`smoke ${JSON.stringify(result)}\n`, error => app.exit(error ? 1 : 0));
    } catch (error) {
      log.write('Desktop smoke test failed\n');
      // CI receives assertion details on stderr. The persistent log contains
      // only a fixed message because errors can include Host response data.
      console.error(error);
      quitting = true;
      destroyMainWindow();
      await host.stop();
      app.exit(1);
    }
  }
}

function applyBackdrop() {
  if (process.platform !== 'darwin' || !window || window.isDestroyed()) return;
  if (window.isMinimized() || !window.isVisible()) {
    window.setVibrancy(null);
    window.setBackgroundColor(nativeTheme.shouldUseDarkColors ? '#202022' : '#eeeef1');
  } else {
    window.setVibrancy('sidebar');
    window.setBackgroundColor('#00000000');
  }
}

async function fatal(error) {
  if (quitting) return;
  log.write(`Host failure: ${error.message}\n`);
  migration?.destroy();
  await host?.stop();
  if (process.argv.includes('--smoke')) { app.exit(1); return; }
  await dialog.showMessageBox({ type: 'error', message: text().startup, detail: `${error.message}\n${logFile}`, buttons: [text().close] });
  quitting = true;
  app.quit();
}

// Keep Electron alive until the explicit quit path finishes stopping the Host.
app.on('window-all-closed', () => {});

app.on('before-quit', event => {
  if (quitting) return;
  event.preventDefault();
  if (quitPending) return;
  quitPending = true;
  void (async () => {
    try {
      const state = await host?.inspect();
      if (exporting || state === null || state && (state.agents || state.generations || state.tools || state.imports)) {
        const { response } = await dialog.showMessageBox({ type: 'warning', message: text().running,
          ...(state?.imports ? { detail: text().unfinishedImports } : {}),
          buttons: [text().cancel, text().quit], defaultId: 0, cancelId: 0 });
        if (response !== 1) return;
      }
      quitting = true;
      migration?.destroy();
      destroyMainWindow();
      await host?.stop();
      app.quit();
    } finally { quitPending = false; }
  })();
});
