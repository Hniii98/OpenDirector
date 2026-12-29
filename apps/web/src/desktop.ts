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

function isTerminalCancelError(error: unknown): boolean {
  if (!error || typeof error !== "object") return false;
  const status = "status" in error ? (error as { status?: unknown }).status : undefined;
  const code = "code" in error ? (error as { code?: unknown }).code : undefined;
  return status === 404 || status === 409 || code === "import_closed" || code === "missing_object" || code === "session_expired";
}

export async function reconcileLateLinkedSelection(
  tasks: MediaTask[],
  cancel: (importId: string) => Promise<unknown>,
  refresh: () => Promise<unknown>,
): Promise<MediaTask[]> {
  let needsRefresh = tasks.some((task) =>
    task.status === "registering" || task.status === "registered" || task.status === "completed");
  const retryable: MediaTask[] = [];
  await Promise.all(tasks.map(async (task) => {
    if (task.status === "completed" || task.status === "cancelled" || task.status === "failed") return;
    try {
      await cancel(task.importId);
    } catch (error) {
      needsRefresh = true;
      if (!isTerminalCancelError(error)) retryable.push(task);
    }
  }));
  if (needsRefresh) await refresh().catch(() => {});
  return retryable;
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
  listTimeoutMs?: number;
  now?: () => number;
}) {
  const maxEntries = options.maxEntries ?? 32;
  const ttlMs = options.ttlMs ?? 120_000;
  const initialBackoffMs = options.initialBackoffMs ?? 1000;
  const maxBackoffMs = options.maxBackoffMs ?? 30_000;
  const listTimeoutMs = options.listTimeoutMs ?? 15_000;
  const now = options.now ?? (() => Date.now());

  type Entry = UnresolvedSelection & {
    createdAt: number;
    nextCheckAt: number;
    backoffMs: number;
    inFlight: boolean;
  };
  type CancelEntry = {
    key: string;
    originProject: string;
    originBase: string;
    task: MediaTask;
    createdAt: number;
    nextCheckAt: number;
    backoffMs: number;
    inFlight: boolean;
  };

  const entries = new Map<string, Entry>();
  const cancels = new Map<string, CancelEntry>();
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
    for (const [key, entry] of cancels) {
      if (!entry.inFlight && timestamp - entry.createdAt >= ttlMs) cancels.delete(key);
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
    for (const entry of cancels.values()) {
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

  const listWithTimeout = (originBase: string): Promise<MediaTask[]> => {
    if (listTimeoutMs <= 0) return options.list(originBase);
    return new Promise<MediaTask[]>((resolve, reject) => {
      const timeout = setTimeout(() => reject(new Error("linked_imports_list_timeout")), listTimeoutMs);
      options.list(originBase).then(
        (value) => { clearTimeout(timeout); resolve(value); },
        (error) => { clearTimeout(timeout); reject(error); },
      );
    });
  };

  const enqueueCancels = (originProject: string, originBase: string, tasks: MediaTask[]) => {
    if (!tasks.length) return;
    const timestamp = now();
    prune(timestamp);
    for (const task of tasks) {
      const key = `${originBase}\0${task.importId}`;
      const existing = cancels.get(key);
      if (existing) {
        existing.task = task;
        if (!existing.inFlight) {
          existing.backoffMs = Math.min(existing.backoffMs * 2, maxBackoffMs);
          existing.nextCheckAt = timestamp + existing.backoffMs;
        }
        continue;
      }
      while (cancels.size >= maxEntries) {
        const oldest = cancels.keys().next().value;
        if (!oldest) break;
        cancels.delete(oldest);
      }
      cancels.set(key, {
        key,
        originProject,
        originBase,
        task,
        createdAt: timestamp,
        backoffMs: initialBackoffMs,
        nextCheckAt: timestamp + initialBackoffMs,
        inFlight: false,
      });
    }
    scheduleNext();
  };

  const cancelNow = async (originProject: string, originBase: string, tasks: MediaTask[]) => {
    const failed = await reconcileLateLinkedSelection(
      tasks,
      (id) => options.cancel(originBase, id),
      () => options.refresh(originProject),
    );
    if (failed.length) enqueueCancels(originProject, originBase, failed);
  };

  const settle = async (entry: Entry, orphans: MediaTask[]) => {
    try {
      if (entry.stale() || !activeHook || !activeHook.accepts(entry.originProject)) {
        const failed = await reconcileLateLinkedSelection(
          orphans,
          (id) => options.cancel(entry.originBase, id),
          () => options.refresh(entry.originProject),
        );
        if (failed.length) enqueueCancels(entry.originProject, entry.originBase, failed);
        entries.delete(entry.selectionId);
        return;
      }
      await activeHook.adopt(orphans, entry.originProject, entry.originBase, entry.stale);
      entries.delete(entry.selectionId);
    } catch {
      entry.inFlight = false;
      entry.backoffMs = Math.min(entry.backoffMs * 2, maxBackoffMs);
      entry.nextCheckAt = now() + entry.backoffMs;
    }
  };

  const reconcile = async (originBase: string, serverTasks: MediaTask[], advanceBackoff = true) => {
    const matching = [...entries.values()].filter((entry) => entry.originBase === originBase && !entry.inFlight);
    const matched: Array<{ entry: Entry; orphans: MediaTask[] }> = [];
    for (const entry of matching) {
      const orphans = serverTasks.filter((task) => task.selectionId === entry.selectionId);
      if (orphans.length) {
        entry.inFlight = true;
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
            serverTasks = await listWithTimeout(originBase);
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

        const dueCancels = new Map<string, { originProject: string; originBase: string; items: CancelEntry[] }>();
        const cancelAt = now();
        for (const entry of cancels.values()) {
          if (entry.inFlight || entry.nextCheckAt > cancelAt) continue;
          const groupKey = `${entry.originProject}\0${entry.originBase}`;
          const group = dueCancels.get(groupKey) ?? {
            originProject: entry.originProject,
            originBase: entry.originBase,
            items: [],
          };
          group.items.push(entry);
          dueCancels.set(groupKey, group);
        }
        for (const group of dueCancels.values()) {
          for (const item of group.items) item.inFlight = true;
          const stillFailed = await reconcileLateLinkedSelection(
            group.items.map((item) => item.task),
            (id) => options.cancel(group.originBase, id),
            () => options.refresh(group.originProject),
          );
          const failedIds = new Set(stillFailed.map((task) => task.importId));
          const finishedAt = now();
          for (const item of group.items) {
            item.inFlight = false;
            if (!failedIds.has(item.task.importId)) {
              cancels.delete(item.key);
            } else {
              item.backoffMs = Math.min(item.backoffMs * 2, maxBackoffMs);
              item.nextCheckAt = finishedAt + item.backoffMs;
            }
          }
        }
      } while (resweepRequested);
    } finally {
      sweeping = false;
      scheduleNext();
    }
  };

  const wake = () => {
    if (!entries.size && !cancels.size) return;
    for (const entry of entries.values()) {
      if (!entry.inFlight) entry.nextCheckAt = 0;
    }
    for (const entry of cancels.values()) {
      if (!entry.inFlight) entry.nextCheckAt = 0;
    }
    clearTimer();
    void sweep();
  };

  return {
    attach(handle: UnresolvedHookHandle) {
      activeHook = handle;
      if (entries.size || cancels.size) wake();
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
    cancel: cancelNow,
    reconcile,
    hasFor(originBase: string) {
      for (const entry of entries.values()) {
        if (entry.originBase === originBase && !entry.inFlight) return true;
      }
      return false;
    },
    size() {
      return entries.size + cancels.size;
    },
    dispose() {
      clearTimer();
      entries.clear();
      cancels.clear();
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
