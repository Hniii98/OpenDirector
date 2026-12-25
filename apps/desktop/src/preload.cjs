const { contextBridge, ipcRenderer, webUtils } = require('electron');
function listen(channel, callback) {
  const listener = (_event, value) => callback(value);
  ipcRenderer.on(channel, listener);
  return () => ipcRenderer.removeListener(channel, listener);
}

contextBridge.exposeInMainWorld('opendirectorDesktop', {
  selectLinkedMedia: request => ipcRenderer.invoke('desktop:linked-import', request),
  relinkMedia: request => ipcRenderer.invoke('desktop:linked-relink', request),
  confirmMedia: request => ipcRenderer.invoke('desktop:media-disclosure', request),
  saveCanvas: (request, plan) => ipcRenderer.invoke('desktop:save-canvas', request, plan),
  openCanvas: (request, file) => {
    const path = webUtils.getPathForFile(file);
    if (path) return ipcRenderer.invoke('desktop:open-canvas', request, path);
  },
  dropLinkedMedia: (request, files) => {
    if (!Array.isArray(files)) return;
    const paths = files.map(file => {
      try { return webUtils.getPathForFile(file); } catch { return ''; }
    });
    return ipcRenderer.invoke('desktop:linked-import', request, paths);
  },
  importPreview: (project, session, task, previewId) =>
    ipcRenderer.invoke('desktop:import-preview', project, session, task, previewId),
  videoPlayback: (project, asset, revision) => ipcRenderer.invoke('desktop:video-playback', project, asset, revision),
  updates: {
    snapshot: () => ipcRenderer.invoke('updates:snapshot'),
    check: () => ipcRenderer.invoke('updates:check'),
    setAutomatic: value => ipcRenderer.invoke('updates:automatic', value),
    skip: version => ipcRenderer.invoke('updates:skip', version),
    open: (kind, version) => ipcRenderer.invoke('updates:open', kind, version),
    subscribe: callback => listen('updates:changed', callback),
    onMenu: callback => listen('updates:menu', callback),
  },
  registerSession: id => ipcRenderer.send('desktop:session', id),
  setLocale: locale => ipcRenderer.send('desktop:locale', locale),
  ...(['darwin', 'win32'].includes(process.platform) ? { showMore: () => ipcRenderer.send('desktop:more') } : {}),
  setExporting: active => ipcRenderer.send('desktop:exporting', active),
  onMigrationDone: callback => {
    const listener = () => callback();
    ipcRenderer.on('desktop:migration-done', listener);
    return () => ipcRenderer.removeListener('desktop:migration-done', listener);
  },
});

function markDesktop() {
  try {
    const preferred = localStorage.getItem('opendirector.lastUnifiedFilesystemProject');
    if (preferred) ipcRenderer.send('desktop:legacy-project', preferred);
  } catch {}
  document.documentElement.dataset.desktopPlatform = process.platform;
  if (['darwin', 'win32'].includes(process.platform)) document.documentElement.dataset.desktopChrome = '';
  const theme = () => ipcRenderer.send('desktop:theme', document.documentElement.dataset.theme === 'light' ? 'light' : 'dark');
  theme();
  new MutationObserver(theme).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
}
if (document.documentElement) markDesktop();
else window.addEventListener('DOMContentLoaded', markDesktop, { once: true });
ipcRenderer.on('desktop:fullscreen', (_event, fullscreen) => {
  if (fullscreen) document.documentElement.dataset.desktopFullscreen = 'true';
  else delete document.documentElement.dataset.desktopFullscreen;
});
