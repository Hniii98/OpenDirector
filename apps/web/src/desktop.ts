/** Desktop lifecycle signals; business commands stay on the shared API. */
export type MediaSelection = {
  project: string; session: string; multiple: boolean; expectedKind?: "image" | "video" | "audio";
};
export type MediaTask = {
  importId: string; assetId: string; name: string; kind: MediaSelection["expectedKind"];
  bytesRead: number; metadata?: { size: number }; preview: boolean; errorCode?: string; retryable: boolean;
  status: "preparing" | "ready" | "registering" | "registered" | "completed" | "cancelled" | "failed";
};
type SelectionResult = { tasks?: MediaTask[]; errorCode?: string };
export type RelinkTarget = {
  operationId: string; commandId: string; assetId: string; bindingVersion: number | null;
};
export type MediaChange = {
  operationId: string; assetId: string; status: "queued" | "running" | "succeeded" | "failed"; errorCode?: string;
};

export interface DesktopBridge {
  selectLinkedMedia?(request: MediaSelection): Promise<SelectionResult>;
  dropLinkedMedia?(request: MediaSelection, files: File[]): Promise<SelectionResult>;
  importPreview?(project: string, session: string, task: string): Promise<string | undefined>;
  relinkMedia?(request: { project: string; session: string } & (RelinkTarget | { targets: RelinkTarget[] })):
    Promise<MediaChange | MediaChange[] | { errorCode: string } | undefined>;
  saveCanvas?(context: { project: string; session: string },
    plan: import("./features/library/canvasArchive.ts").CanvasPlan): Promise<{ saved?: boolean; errorCode?: string; message?: string }>;
  openCanvas?(context: { project: string; session: string }, file: File): Promise<
    import("./features/library/canvasArchive.ts").StagedCanvas | { errorCode: string; message?: string } | undefined>;
  confirmMedia?(request: { project: string; session: string; command: unknown }): Promise<boolean>;
  videoPlayback?(project: string, asset: string, revision: number): Promise<string | undefined>;
  registerSession(id: string): void;
  setLocale(locale: "zh-CN" | "en-US"): void;
  showMore?(): void;
  updates?: DesktopUpdates;
  setExporting(active: boolean): void;
  onMigrationDone?(callback: () => void): () => void;
}

export interface UpdateSnapshot {
  installation?: "desktop" | "editable" | "pip" | "uv" | "source" | "unknown";
  upgradeMethod?: "download" | "source" | "pip" | "uv" | "manual";
  releaseUrl?: string;
  downloadUrl?: string | null;
  current: string;
  platform: string;
  latest: string | null;
  compatible: string | null;
  notes: string;
  status: "idle" | "available" | "current" | "pending";
  checking: boolean;
  error: "network" | "timeout" | "limited" | "server" | "invalid" | "storage" | null;
  lastSuccess: number | null;
  retryAt: number | null;
  automatic: boolean;
  canAutomate: boolean;
  badge: boolean;
  skipped: string | null;
}

export interface DesktopUpdates {
  snapshot(): Promise<UpdateSnapshot>;
  check(): Promise<UpdateSnapshot>;
  setAutomatic(enabled: boolean): Promise<UpdateSnapshot>;
  skip(version: string): Promise<UpdateSnapshot>;
  open(kind: "release" | "download", version: string): Promise<boolean>;
  open(kind: "releases"): Promise<boolean>;
  subscribe(listener: (snapshot: UpdateSnapshot) => void): () => void;
  onMenu?(listener: () => void): () => void;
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
