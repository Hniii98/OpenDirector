/** Desktop lifecycle signals; business commands stay on the shared API. */
export type MediaSelection = {
  project: string; session: string; multiple: boolean; expectedKind?: "image" | "video" | "audio";
};
export type MediaTask = {
  importId: string; assetId: string; name: string; kind: MediaSelection["expectedKind"];
  bytesRead: number; metadata?: { size: number }; preview: boolean; previewId?: string; errorCode?: string; retryable: boolean;
  status: "preparing" | "ready" | "registering" | "registered" | "completed" | "cancelled" | "failed";
};
type SelectionResult = { tasks?: MediaTask[]; errorCode?: string };
export type RelinkTarget = {
  operationId: string; commandId: string; assetId: string; bindingVersion: number | null;
};
export type MediaChange = {
  operationId: string; assetId: string; status: "queued" | "running" | "succeeded" | "failed"; errorCode?: string;
  action?: "consolidate" | "file" | "folder";
};

export function nextWholeFileSource(useWholeFile: boolean, source?: string | null): string | undefined {
  return useWholeFile && source ? source : undefined;
}

export async function reconcileLateLinkedSelection(
  tasks: MediaTask[],
  cancel: (importId: string) => Promise<unknown>,
  refresh: () => Promise<unknown>,
) {
  let needsRefresh = tasks.some((task) =>
    task.status === "registering" || task.status === "registered" || task.status === "completed");
  await Promise.all(tasks.map(async (task) => {
    try {
      await cancel(task.importId);
    } catch {
      needsRefresh = true;
    }
  }));
  if (needsRefresh) await refresh().catch(() => {});
}

export async function resolvePlaybackMedia(opts: {
  pinned: boolean;
  linkedEnabled: boolean;
  wholeFile: boolean;
  stream: () => Promise<string | undefined>;
  isLinked: () => Promise<boolean>;
  wholeFileUrl: () => Promise<string>;
}): Promise<{ src: string; streaming: boolean } | undefined> {
  if (opts.pinned && !opts.wholeFile) {
    const src = await opts.stream();
    if (src) return { src, streaming: true };
  }
  if (opts.pinned && opts.linkedEnabled && await opts.isLinked()) {
    if (opts.wholeFile) {
      const src = await opts.stream();
      return src ? { src, streaming: true } : undefined;
    }
    return undefined;
  }
  const src = await opts.wholeFileUrl();
  return { src, streaming: false };
}

export function linkedOriginalState(status: string, task?: MediaTask, operation?: MediaChange) {
  const busy = operation?.status === "queued" || operation?.status === "running";
  return {
    visible: !task || task.status === "completed" || task.status === "registered" ||
      (task.status === "failed" && task.errorCode === "placement"),
    status: busy ? "running" : status,
    error: operation?.status === "failed" ? operation.errorCode : undefined,
    mismatch: operation?.status === "failed" && operation.errorCode === "content_changed" &&
      operation.action !== "consolidate",
    busy,
  };
}

function boundAssetId(binding: unknown): string | undefined {
  if (!binding || typeof binding !== "object" || !("objectRef" in binding)) return undefined;
  const ref = (binding as { objectRef?: { assetId?: string } | null }).objectRef;
  return typeof ref?.assetId === "string" ? ref.assetId : undefined;
}

function boundDocumentId(binding: unknown): string | undefined {
  if (!binding || typeof binding !== "object" || !("objectRef" in binding)) return undefined;
  const ref = (binding as { objectRef?: { documentId?: string } | null }).objectRef;
  return typeof ref?.documentId === "string" ? ref.documentId : undefined;
}

export function boundCanvasItemIds(
  snapshot: { readonly canvasItems: readonly { id: string; visible?: boolean; binding?: unknown }[] } | undefined,
  assetId: string,
): Set<string> {
  return new Set(
    (snapshot?.canvasItems ?? [])
      .filter((item) => item.visible !== false && boundAssetId(item.binding) === assetId)
      .map((item) => item.id),
  );
}

export function assetBoundOnCanvas(
  snapshot: {
    readonly canvasItems: readonly { id: string; visible?: boolean; binding?: unknown }[];
    readonly documents?: readonly { id: string; data?: unknown }[];
  } | undefined,
  assetId: string,
  targetId?: string,
  priorItemIds?: ReadonlySet<string>,
): boolean {
  if (!snapshot || !assetId) return false;
  if (targetId) {
    const item = snapshot.canvasItems.find((candidate) => candidate.id === targetId);
    if (!item) return false;
    if (boundAssetId(item.binding) === assetId) return true;
    const docId = boundDocumentId(item.binding);
    if (!docId || !snapshot.documents) return false;
    const doc = snapshot.documents.find((candidate) => candidate.id === docId);
    return doc ? JSON.stringify(doc.data ?? null).includes(assetId) : false;
  }
  return snapshot.canvasItems.some(
    (item) => item.visible !== false && boundAssetId(item.binding) === assetId && !priorItemIds?.has(item.id),
  );
}

export interface DesktopBridge {
  confirmMedia?(request: { project: string; session: string; command: unknown }): Promise<boolean>;
  selectLinkedMedia?(request: MediaSelection): Promise<SelectionResult>;
  dropLinkedMedia?(request: MediaSelection, files: File[]): Promise<SelectionResult>;
  importPreview?(project: string, session: string, task: string, previewId: string): Promise<string | undefined>;
  relinkMedia?(request: { project: string; session: string } & (RelinkTarget | { targets: RelinkTarget[] })):
    Promise<MediaChange | MediaChange[] | { errorCode: string } | undefined>;
  saveCanvas?(context: { project: string; session: string },
    plan: import("./features/library/canvasArchive.ts").CanvasPlan): Promise<{ saved?: boolean; errorCode?: string; message?: string }>;
  openCanvas?(context: { project: string; session: string }, file: File): Promise<
    import("./features/library/canvasArchive.ts").StagedCanvas | { errorCode: string; message?: string } | undefined>;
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
