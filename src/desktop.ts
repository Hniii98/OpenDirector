export interface DesktopLinkedVideoSource {
  sourceId: string;
  projectId: string;
  title: string;
  mimeType: string;
  size: number;
  modifiedAt: string;
  durationSeconds: number;
  width?: number | null;
  height?: number | null;
}

export type DesktopPickLinkedVideoResult =
  | { ok: true; source: DesktopLinkedVideoSource }
  | { ok: false; code: string; message: string }
  | null;

/** Desktop lifecycle signals; business commands stay on the shared API. */
export interface DesktopBridge {
  registerSession(id: string): void;
  setLocale(locale: "zh-CN" | "en-US"): void;
  showMore?(): void;
  setExporting(active: boolean): void;
  pickLinkedVideo?(projectId: string): Promise<DesktopPickLinkedVideoResult>;
}

declare global {
  interface Window { opendirectorDesktop?: DesktopBridge }
}

let exportsInProgress = 0;
export function desktopExportStarted(): () => void {
  exportsInProgress += 1;
  globalThis.window?.opendirectorDesktop?.setExporting(true);
  let finished = false;
  return () => {
    if (finished) return;
    finished = true;
    exportsInProgress -= 1;
    globalThis.window?.opendirectorDesktop?.setExporting(exportsInProgress > 0);
  };
}
