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

function runBounded<T>(
  fn: (signal: AbortSignal) => Promise<T>,
  timeoutMs: number,
  label: string,
  parentSignal?: AbortSignal,
): Promise<T> {
  if (parentSignal?.aborted) {
    return Promise.reject(parentSignal.reason ?? new DOMException("Aborted", "AbortError"));
  }
  const controller = new AbortController();
  const onParentAbort = () => controller.abort(parentSignal?.reason);
  parentSignal?.addEventListener("abort", onParentAbort, { once: true });
  const cleanup = () => parentSignal?.removeEventListener("abort", onParentAbort);
  if (timeoutMs <= 0) {
    return Promise.resolve()
      .then(() => fn(controller.signal))
      .finally(cleanup);
  }
  return new Promise<T>((resolve, reject) => {
    const timeout = setTimeout(() => {
      controller.abort();
      cleanup();
      reject(new Error(label));
    }, timeoutMs);
    Promise.resolve()
      .then(() => fn(controller.signal))
      .then(
        (value) => { clearTimeout(timeout); cleanup(); resolve(value); },
        (error) => { clearTimeout(timeout); cleanup(); reject(error); },
      );
  });
}

export async function reconcileLateLinkedSelection(
  tasks: MediaTask[],
  cancel: (importId: string, signal?: AbortSignal) => Promise<unknown>,
  refresh: (signal?: AbortSignal) => Promise<unknown>,
  timeoutMs = 15_000,
  parentSignal?: AbortSignal,
): Promise<MediaTask[]> {
  let needsRefresh = tasks.some((task) =>
    task.status === "registering" || task.status === "registered" || task.status === "completed");
  const retryable: MediaTask[] = [];
  await Promise.all(tasks.map(async (task) => {
    if (task.status === "completed" || task.status === "cancelled" || task.status === "failed") return;
    try {
      await runBounded((signal) => cancel(task.importId, signal), timeoutMs, "linked_import_cancel_timeout", parentSignal);
    } catch (error) {
      needsRefresh = true;
      if (!isTerminalCancelError(error)) retryable.push(task);
    }
  }));
  if (needsRefresh) {
    await runBounded((signal) => refresh(signal), timeoutMs, "linked_import_refresh_timeout", parentSignal).catch(() => {});
  }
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
    signal?: AbortSignal,
  ) => Promise<void>;
};

export function createUnresolvedSelectionScheduler(options: {
  list: (originBase: string, signal?: AbortSignal) => Promise<MediaTask[]>;
  cancel: (originBase: string, importId: string, signal?: AbortSignal) => Promise<unknown>;
  refresh: (originProject: string, signal?: AbortSignal) => Promise<unknown>;
  maxEntries?: number;
  ttlMs?: number;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
  requestTimeoutMs?: number;
  now?: () => number;
}) {
  const maxEntries = options.maxEntries ?? 32;
  const ttlMs = options.ttlMs ?? 120_000;
  const initialBackoffMs = options.initialBackoffMs ?? 1000;
  const maxBackoffMs = options.maxBackoffMs ?? 30_000;
  const requestTimeoutMs = options.requestTimeoutMs ?? 15_000;
  const now = options.now ?? (() => Date.now());

  type ItemBase = {
    key: string;
    originProject: string;
    originBase: string;
    createdAt: number;
    nextCheckAt: number;
    backoffMs: number;
    inFlight: boolean;
  };
  type SchedulerItem =
    | (ItemBase & { kind: "discover"; selection: UnresolvedSelection })
    | (ItemBase & { kind: "cancel"; task: MediaTask });

  const items = new Map<string, SchedulerItem>();
  let activeHook: UnresolvedHookHandle | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let sweeping = false;
  let resweepRequested = false;
  let disposed = false;

  const clearTimer = () => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
  };

  const prune = (timestamp: number) => {
    for (const [key, item] of items) {
      if (!item.inFlight && timestamp - item.createdAt >= ttlMs) items.delete(key);
    }
  };

  const failItem = (item: SchedulerItem, timestamp: number) => {
    item.inFlight = false;
    item.backoffMs = Math.min(item.backoffMs * 2, maxBackoffMs);
    item.nextCheckAt = timestamp + item.backoffMs;
  };

  const scheduleNext = () => {
    clearTimer();
    if (disposed) return;
    const timestamp = now();
    prune(timestamp);
    let earliest: number | undefined;
    for (const item of items.values()) {
      if (item.inFlight) continue;
      const delay = Math.max(0, item.nextCheckAt - timestamp);
      if (earliest === undefined || delay < earliest) earliest = delay;
    }
    if (earliest === undefined) return;
    timer = setTimeout(() => {
      timer = undefined;
      void sweep();
    }, Math.max(1, earliest));
  };

  type SchedulerItemInput =
    | { kind: "discover"; key: string; originProject: string; originBase: string; selection: UnresolvedSelection }
    | { kind: "cancel"; key: string; originProject: string; originBase: string; task: MediaTask };

  const oldestDiscoverKey = (): string | undefined => {
    for (const [key, item] of items) {
      if (item.kind === "discover") return key;
    }
    return undefined;
  };

  const upsertItem = (next: SchedulerItemInput, timestamp = now()) => {
    prune(timestamp);
    const existing = items.get(next.key);
    if (existing) {
      if (existing.kind === "discover" && next.kind === "discover") {
        existing.selection = next.selection;
      } else if (existing.kind === "cancel" && next.kind === "cancel") {
        existing.task = next.task;
      }
      if (!existing.inFlight) failItem(existing, timestamp);
      return;
    }
    while (items.size >= maxEntries) {
      const victim = oldestDiscoverKey();
      if (!victim) {
        if (next.kind === "discover") return;
        break;
      }
      items.delete(victim);
    }
    items.set(next.key, {
      ...next,
      createdAt: timestamp,
      backoffMs: initialBackoffMs,
      nextCheckAt: timestamp + initialBackoffMs,
      inFlight: false,
    } as SchedulerItem);
  };

  const enqueueCancels = (originProject: string, originBase: string, tasks: MediaTask[]) => {
    if (disposed || !tasks.length) return;
    const timestamp = now();
    for (const task of tasks) {
      upsertItem({
        kind: "cancel",
        key: `c\0${originBase}\0${task.importId}`,
        originProject,
        originBase,
        task,
      }, timestamp);
    }
    scheduleNext();
  };

  const cancelNow = async (originProject: string, originBase: string, tasks: MediaTask[], signal?: AbortSignal) => {
    const failed = await reconcileLateLinkedSelection(
      tasks,
      (id, requestSignal) => options.cancel(originBase, id, requestSignal),
      (requestSignal) => options.refresh(originProject, requestSignal),
      requestTimeoutMs,
      signal,
    );
    if (failed.length) enqueueCancels(originProject, originBase, failed);
  };

  const cancelAndCleanup = async (
    item: Extract<SchedulerItem, { kind: "discover" }>,
    orphans: MediaTask[],
  ) => {
    const failed = await reconcileLateLinkedSelection(
      orphans,
      (id, signal) => options.cancel(item.originBase, id, signal),
      (signal) => options.refresh(item.originProject, signal),
      requestTimeoutMs,
    );
    if (failed.length) enqueueCancels(item.originProject, item.originBase, failed);
    items.delete(item.key);
  };

  const settle = async (item: Extract<SchedulerItem, { kind: "discover" }>, orphans: MediaTask[]) => {
    try {
      if (item.selection.stale() || !activeHook || !activeHook.accepts(item.originProject)) {
        await cancelAndCleanup(item, orphans);
        return;
      }
      if (orphans.some((task) => task.status === "completed" || task.status === "registered")) {
        await runBounded(
          (signal) => options.refresh(item.originProject, signal),
          requestTimeoutMs,
          "linked_import_adopt_refresh_timeout",
        );
      }
      if (item.selection.stale() || !activeHook || !activeHook.accepts(item.originProject)) {
        await cancelAndCleanup(item, orphans);
        return;
      }
      const hook = activeHook;
      await runBounded(
        (signal) => hook.adopt(orphans, item.originProject, item.originBase, item.selection.stale, signal),
        requestTimeoutMs,
        "linked_import_adopt_timeout",
      );
      items.delete(item.key);
    } catch {
      if (item.selection.stale() || !activeHook || !activeHook.accepts(item.originProject)) {
        await cancelAndCleanup(item, orphans);
      } else {
        failItem(item, now());
      }
    }
  };

  const reconcile = async (originBase: string, serverTasks: MediaTask[], advanceBackoff = true) => {
    const matched: Array<{ item: Extract<SchedulerItem, { kind: "discover" }>; orphans: MediaTask[] }> = [];
    const timestamp = now();
    for (const item of items.values()) {
      if (item.kind !== "discover" || item.originBase !== originBase || item.inFlight) continue;
      const orphans = serverTasks.filter((task) => task.selectionId === item.selection.selectionId);
      if (orphans.length) {
        item.inFlight = true;
        matched.push({ item, orphans });
      } else if (advanceBackoff) {
        failItem(item, timestamp);
      }
    }
    for (const entry of matched) {
      await settle(entry.item, entry.orphans);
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
        const dueDiscover = new Map<string, Array<Extract<SchedulerItem, { kind: "discover" }>>>();
        const dueCancels = new Map<string, { originProject: string; originBase: string; group: Array<Extract<SchedulerItem, { kind: "cancel" }>> }>();
        for (const item of items.values()) {
          if (item.inFlight || item.nextCheckAt > timestamp) continue;
          if (item.kind === "discover") {
            const list = dueDiscover.get(item.originBase) ?? [];
            list.push(item);
            dueDiscover.set(item.originBase, list);
          } else {
            const groupKey = `${item.originProject}\0${item.originBase}`;
            const entry = dueCancels.get(groupKey) ?? {
              originProject: item.originProject,
              originBase: item.originBase,
              group: [],
            };
            entry.group.push(item);
            dueCancels.set(groupKey, entry);
          }
        }
        for (const [originBase, group] of dueDiscover) {
          for (const item of group) item.inFlight = true;
          let serverTasks: MediaTask[] | undefined;
          try {
            serverTasks = await runBounded(
              (signal) => options.list(originBase, signal),
              requestTimeoutMs,
              "linked_imports_list_timeout",
            );
          } catch {
            const failedAt = now();
            for (const item of group) failItem(item, failedAt);
            continue;
          }
          for (const item of group) item.inFlight = false;
          await reconcile(originBase, serverTasks, true);
        }
        for (const entry of dueCancels.values()) {
          for (const item of entry.group) item.inFlight = true;
          const stillFailed = await reconcileLateLinkedSelection(
            entry.group.map((item) => item.task),
            (id, signal) => options.cancel(entry.originBase, id, signal),
            (signal) => options.refresh(entry.originProject, signal),
            requestTimeoutMs,
          );
          const failedIds = new Set(stillFailed.map((task) => task.importId));
          const finishedAt = now();
          for (const item of entry.group) {
            if (!failedIds.has(item.task.importId)) {
              items.delete(item.key);
            } else {
              failItem(item, finishedAt);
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
    if (!items.size) return;
    for (const item of items.values()) {
      if (!item.inFlight) item.nextCheckAt = 0;
    }
    clearTimer();
    void sweep();
  };

  return {
    attach(handle: UnresolvedHookHandle) {
      activeHook = handle;
      if (items.size) wake();
      return () => {
        if (activeHook === handle) activeHook = undefined;
      };
    },
    wake,
    remember(selection: UnresolvedSelection) {
      upsertItem({
        kind: "discover",
        key: `d\0${selection.selectionId}`,
        originProject: selection.originProject,
        originBase: selection.originBase,
        selection,
      });
      scheduleNext();
    },
    cancel: cancelNow,
    refresh(originProject: string) {
      return runBounded(
        (signal) => options.refresh(originProject, signal),
        requestTimeoutMs,
        "linked_import_adopt_refresh_timeout",
      );
    },
    reconcile,
    hasFor(originBase: string) {
      for (const item of items.values()) {
        if (item.kind === "discover" && item.originBase === originBase && !item.inFlight) return true;
      }
      return false;
    },
    size() {
      return items.size;
    },
    dispose() {
      disposed = true;
      clearTimer();
      items.clear();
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
