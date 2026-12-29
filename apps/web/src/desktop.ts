/** Desktop lifecycle signals; business commands stay on the shared API. */
export type MediaSelection = {
  project: string; session: string; multiple: boolean; expectedKind?: "image" | "video" | "audio";
  selectionId?: string;
};
export type MediaTask = {
  importId: string; assetId: string; name: string; kind: MediaSelection["expectedKind"];
  selectionId?: string | null;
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

export type UnresolvedSelection = {
  selectionId: string;
  originProject: string;
  originBase: string;
  stale: () => boolean;
};

export type UnresolvedHookHandle = {
  accepts: (originProject: string) => boolean;
  adopt: (
    orphans: MediaTask[],
    originProject: string,
    originBase: string,
    isStale: () => boolean,
  ) => Promise<void>;
};

export function createUnresolvedSelectionScheduler(options: {
  list: (originBase: string) => Promise<MediaTask[]>;
  cancel: (originBase: string, importId: string) => Promise<unknown>;
  refresh: (originProject: string) => Promise<unknown>;
  maxEntries?: number;
  ttlMs?: number;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
  now?: () => number;
}) {
  const maxEntries = options.maxEntries ?? 32;
  const ttlMs = options.ttlMs ?? 120_000;
  const initialBackoffMs = options.initialBackoffMs ?? 1000;
  const maxBackoffMs = options.maxBackoffMs ?? 30_000;
  const now = options.now ?? (() => Date.now());

  type Entry = UnresolvedSelection & {
    createdAt: number;
    nextCheckAt: number;
    backoffMs: number;
    inFlight: boolean;
  };

  const entries = new Map<string, Entry>();
  let activeHook: UnresolvedHookHandle | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let sweeping = false;
  let resweepRequested = false;

  const clearTimer = () => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
  };

  const prune = (timestamp: number) => {
    for (const [id, entry] of entries) {
      if (!entry.inFlight && timestamp - entry.createdAt >= ttlMs) entries.delete(id);
    }
  };

  const scheduleNext = () => {
    clearTimer();
    const timestamp = now();
    prune(timestamp);
    let earliest: number | undefined;
    for (const entry of entries.values()) {
      if (entry.inFlight) continue;
      const delay = Math.max(0, entry.nextCheckAt - timestamp);
      if (earliest === undefined || delay < earliest) earliest = delay;
    }
    if (earliest === undefined) return;
    timer = setTimeout(() => {
      timer = undefined;
      void sweep();
    }, Math.max(1, earliest));
  };

  const settle = async (entry: Entry, orphans: MediaTask[]) => {
    if (entry.stale() || !activeHook || !activeHook.accepts(entry.originProject)) {
      await reconcileLateLinkedSelection(
        orphans,
        (id) => options.cancel(entry.originBase, id),
        () => options.refresh(entry.originProject),
      );
      return;
    }
    await activeHook.adopt(orphans, entry.originProject, entry.originBase, entry.stale);
  };

  const reconcile = async (originBase: string, serverTasks: MediaTask[], advanceBackoff = true) => {
    const matching = [...entries.values()].filter((entry) => entry.originBase === originBase && !entry.inFlight);
    const matched: Array<{ entry: Entry; orphans: MediaTask[] }> = [];
    for (const entry of matching) {
      const orphans = serverTasks.filter((task) => task.selectionId === entry.selectionId);
      if (orphans.length) {
        entries.delete(entry.selectionId);
        matched.push({ entry, orphans });
      } else if (advanceBackoff) {
        entry.backoffMs = Math.min(entry.backoffMs * 2, maxBackoffMs);
        entry.nextCheckAt = now() + entry.backoffMs;
      }
    }
    for (const item of matched) {
      await settle(item.entry, item.orphans);
    }
    scheduleNext();
  };

  const sweep = async (): Promise<void> => {
    if (sweeping) {
      resweepRequested = true;
      return;
    }
    sweeping = true;
    try {
      do {
        resweepRequested = false;
        const timestamp = now();
        prune(timestamp);
        const due = new Map<string, Entry[]>();
        for (const entry of entries.values()) {
          if (entry.inFlight || entry.nextCheckAt > timestamp) continue;
          const group = due.get(entry.originBase) ?? [];
          group.push(entry);
          due.set(entry.originBase, group);
        }
        for (const [originBase, group] of due) {
          for (const entry of group) entry.inFlight = true;
          let serverTasks: MediaTask[] | undefined;
          try {
            serverTasks = await options.list(originBase);
          } catch {
            const failedAt = now();
            for (const entry of group) {
              entry.inFlight = false;
              entry.backoffMs = Math.min(entry.backoffMs * 2, maxBackoffMs);
              entry.nextCheckAt = failedAt + entry.backoffMs;
            }
            continue;
          }
          for (const entry of group) entry.inFlight = false;
          await reconcile(originBase, serverTasks, true);
        }
      } while (resweepRequested);
    } finally {
      sweeping = false;
      scheduleNext();
    }
  };

  const wake = () => {
    if (!entries.size) return;
    for (const entry of entries.values()) {
      if (!entry.inFlight) entry.nextCheckAt = 0;
    }
    clearTimer();
    void sweep();
  };

  return {
    attach(handle: UnresolvedHookHandle) {
      activeHook = handle;
      if (entries.size) wake();
      return () => {
        if (activeHook === handle) activeHook = undefined;
      };
    },
    wake,
    remember(entry: UnresolvedSelection) {
      const timestamp = now();
      prune(timestamp);
      while (entries.size >= maxEntries) {
        const oldest = entries.keys().next().value;
        if (!oldest) break;
        entries.delete(oldest);
      }
      entries.set(entry.selectionId, {
        ...entry,
        createdAt: timestamp,
        backoffMs: initialBackoffMs,
        nextCheckAt: timestamp + initialBackoffMs,
        inFlight: false,
      });
      scheduleNext();
    },
    reconcile,
    hasFor(originBase: string) {
      for (const entry of entries.values()) {
        if (entry.originBase === originBase && !entry.inFlight) return true;
      }
      return false;
    },
    size() {
      return entries.size;
    },
    dispose() {
      clearTimer();
      entries.clear();
      activeHook = undefined;
    },
  };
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
  snapshot: { readonly canvasItems: readonly { id: string; visible?: boolean; binding?: unknown }[] } | undefined,
  assetId: string,
  targetId?: string,
  priorItemIds?: ReadonlySet<string>,
): boolean {
  if (!snapshot || !assetId) return false;
  if (targetId) {
    const item = snapshot.canvasItems.find((candidate) => candidate.id === targetId);
    return Boolean(item && boundAssetId(item.binding) === assetId);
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
