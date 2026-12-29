import { useEffect, useRef, useState } from "react";
import { ApiError, errorMessage, headers, json, request, responseError, sessionId } from "../../../backend/api.ts";
import { creationClient, creationPath, assetReference } from "../../../backend/creationClient.ts";
import { assetSource } from "../../../backend/assetSource.ts";
import { assetBoundOnCanvas, boundCanvasItemIds, linkedOriginalState, reconcileLateLinkedSelection } from "../../../desktop.ts";
import type { MediaChange, MediaSelection, MediaTask, RelinkTarget } from "../../../desktop.ts";
import type { Translate } from "../../../i18n/I18nProvider.tsx";
import type { CanvasNode } from "../../providers/model.ts";
import { uploadTargetUnchanged } from "./entryPoints.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

type Original = Omit<RelinkTarget, "operationId"> & {
  status: "online" | "offline" | "unbound" | "unauthorized" | "content_changed" | "storage_unavailable" | "verifying" | "unverified";
  bytesRead?: number;
  errorCode?: string;
};
const target = ({ assetId, commandId, bindingVersion }: Original): RelinkTarget =>
  ({ assetId, commandId, bindingVersion, operationId: crypto.randomUUID() });

function reason(t: Translate, code?: string) {
  switch (code) {
    case "source_offline": case "source_unbound": case "source_unauthorized":
    case "source_format": case "source_ambiguous": case "content_changed": case "unverified":
    case "command_conflict": case "online": case "offline": case "unauthorized": case "verifying":
    case "unbound": case "cancelled": case "registered": case "running": case "preparing":
    case "placement":
      return t(`canvas.linked.${code}`);
    default: return t("canvas.linked.failed");
  }
}

type Placement = (task: MediaTask, index: number, signal?: AbortSignal, retrying?: boolean) => Promise<void>;
type PendingLinkedEntry = {
  task: MediaTask;
  apply: () => Promise<void>;
  retryApply: (signal?: AbortSignal) => Promise<void>;
  replaceTargetId?: string;
  signal?: AbortSignal;
  running?: boolean;
};
type TaskItem = MediaTask & {
  replaceTargetId?: string;
  retryApply?: (signal?: AbortSignal) => Promise<void>;
  retrying?: boolean;
};
type TargetSlot = {
  controller: AbortController;
  holds: number;
  gate?: { promise: Promise<void>; open: () => void };
  lastCommit?: { before: CanvasNode; after: CanvasNode };
};
const active = (task: MediaTask) => !task.errorCode && !["completed", "cancelled", "failed"].includes(task.status);

type UnresolvedSelection = {
  selectionId: string;
  originProject: string;
  originBase: string;
  stale: () => boolean;
  createdAt: number;
  nextCheckAt: number;
  backoffMs: number;
  inFlight?: boolean;
};
const MAX_UNRESOLVED_SELECTIONS = 32;
const UNRESOLVED_SELECTION_TTL_MS = 120_000;
const unresolvedSelections = new Map<string, UnresolvedSelection>();

function pruneUnresolvedSelections(now: number) {
  for (const [id, entry] of unresolvedSelections) {
    if (now - entry.createdAt >= UNRESOLVED_SELECTION_TTL_MS) unresolvedSelections.delete(id);
  }
}

export function useLinkedMedia(rt: WorkspaceRuntime) {
  const project = rt.doc.id;
  const base = creationPath(project);
  const desktop = window.opendirectorDesktop;
  const enabled = !!desktop?.selectLinkedMedia;
  const { t, notify, setPanel, historyRef, projectInstallVersion } = rt;
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const tasksRef = useRef<TaskItem[]>(tasks);
  tasksRef.current = tasks;
  const [copy, setCopy] = useState(false);
  const [unresolvedTick, setUnresolvedTick] = useState(0);
  const mountedRef = useRef(true);
  const lastSweepContext = useRef<{ project: string; visible: boolean } | null>(null);
  const pending = useRef(new Map<string, PendingLinkedEntry>());
  const observed = useRef(new Set<string>());
  const targetSlots = useRef(new Map<string, TargetSlot>());
  const projectAbort = useRef(new AbortController());
  const visible = rt.panel === "assets";
  const busy = tasks.some(active);
  const current = () => historyRef.current.present.id === project;
  const bumpUnresolved = () => {
    if (mountedRef.current) setUnresolvedTick((n) => n + 1);
  };
  const rememberUnresolved = (
    entry: Pick<UnresolvedSelection, "selectionId" | "originProject" | "originBase" | "stale">,
  ) => {
    const now = Date.now();
    pruneUnresolvedSelections(now);
    while (unresolvedSelections.size >= MAX_UNRESOLVED_SELECTIONS) {
      const oldest = unresolvedSelections.keys().next().value;
      if (!oldest) break;
      unresolvedSelections.delete(oldest);
    }
    unresolvedSelections.set(entry.selectionId, {
      ...entry,
      createdAt: now,
      backoffMs: 1000,
      nextCheckAt: now + 1000,
    });
    bumpUnresolved();
  };
  const settleLostOrphans = async (
    orphans: MediaTask[],
    originProject: string,
    originBase: string,
    isStale: () => boolean,
  ) => {
    if (isStale() || historyRef.current.present.id !== originProject) {
      await reconcileLateLinkedSelection(
        orphans,
        (id) => request(originBase + "/linked-imports/" + id, { method: "DELETE" }),
        () => creationClient(originProject).refresh(),
      );
      return;
    }
    for (const task of orphans) {
      if (active(task) || (task.status === "failed" && task.retryable)) observed.current.add(task.importId);
    }
    if (orphans.some((task) => task.status === "completed" || task.status === "registered")) {
      await creationClient(originProject).refresh().catch(() => {});
    }
    if (isStale() || historyRef.current.present.id !== originProject) {
      for (const task of orphans) observed.current.delete(task.importId);
      await reconcileLateLinkedSelection(
        orphans,
        (id) => request(originBase + "/linked-imports/" + id, { method: "DELETE" }),
        () => creationClient(originProject).refresh(),
      );
      return;
    }
    merge(orphans);
    setPanel("assets");
  };
  const reconcileUnresolvedList = async (originBase: string, serverTasks: MediaTask[]) => {
    const entries = [...unresolvedSelections.values()].filter((entry) => entry.originBase === originBase);
    for (const entry of entries) {
      const orphans = serverTasks.filter((task) => task.selectionId === entry.selectionId);
      if (orphans.length) {
        unresolvedSelections.delete(entry.selectionId);
        bumpUnresolved();
        await settleLostOrphans(orphans, entry.originProject, entry.originBase, entry.stale);
      } else {
        entry.backoffMs = Math.min(entry.backoffMs * 2, 30_000);
        entry.nextCheckAt = Date.now() + entry.backoffMs;
      }
    }
  };
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  const slotOf = (targetId: string) => {
    let slot = targetSlots.current.get(targetId);
    if (!slot) {
      slot = { controller: new AbortController(), holds: 0 };
      targetSlots.current.set(targetId, slot);
    }
    return slot;
  };
  const hold = (targetId: string) => {
    const slot = slotOf(targetId);
    slot.holds += 1;
    if (!slot.gate) {
      let open!: () => void;
      const promise = new Promise<void>((resolve) => { open = resolve; });
      slot.gate = { promise, open };
    }
    return slot;
  };
  const unhold = (slot: TargetSlot) => {
    slot.holds = Math.max(0, slot.holds - 1);
    if (slot.holds === 0 && slot.gate) {
      const { open } = slot.gate;
      slot.gate = undefined;
      open();
    }
  };
  const merge = (updates: TaskItem[]) => setTasks((previous) => {
    const byId = new Map(previous.map((task) => [task.importId, task]));
    for (const task of updates) byId.set(task.importId, task);
    return [...byId.values()];
  });

  async function commitTarget<T>(
    targetId: string,
    signal: AbortSignal | undefined,
    expected: CanvasNode,
    run: (rebased: CanvasNode, recordCommit: (before: CanvasNode, after: CanvasNode) => void) => Promise<T>,
  ): Promise<T | undefined> {
    for (;;) {
      if (signal?.aborted || projectAbort.current.signal.aborted) return undefined;
      const gate = targetSlots.current.get(targetId)?.gate?.promise;
      if (!gate) break;
      await new Promise<void>((resolve) => {
        const done = () => {
          signal?.removeEventListener("abort", done);
          projectAbort.current.signal.removeEventListener("abort", done);
          resolve();
        };
        signal?.addEventListener("abort", done, { once: true });
        projectAbort.current.signal.addEventListener("abort", done, { once: true });
        void gate.then(done);
      });
    }
    if (signal?.aborted || projectAbort.current.signal.aborted) return undefined;
    const slot = hold(targetId);
    try {
      const rebased = slot.lastCommit && uploadTargetUnchanged(expected, slot.lastCommit.before)
        ? slot.lastCommit.after
        : expected;
      return await run(rebased, (before, after) => {
        slot.lastCommit = { before, after };
      });
    } finally {
      unhold(slot);
    }
  }

  const clearPlacementFailures = (assetId?: string, replaceTargetId?: string, upsert?: TaskItem) => {
    setTasks((previous) => {
      const byId = new Map(previous
        .filter((item) => !(
          item.status === "failed" &&
          item.errorCode === "placement" &&
          ((assetId && item.assetId === assetId) ||
            (replaceTargetId && item.replaceTargetId === replaceTargetId))
        ))
        .map((item) => [item.importId, item]));
      if (upsert) byId.set(upsert.importId, upsert);
      return [...byId.values()];
    });
  };
  const clearPlacementFailure = (assetId: string) => clearPlacementFailures(assetId);

  async function runPlacement(
    task: MediaTask,
    originProject: string,
    applyFn: () => Promise<void>,
    replaceTargetId: string | undefined,
    signal: AbortSignal | undefined,
    retryApply: (retrySignal?: AbortSignal) => Promise<void>,
  ) {
    const priorItemIds = boundCanvasItemIds(creationClient(originProject).snapshot, task.assetId);
    try {
      await applyFn();
      if (!signal?.aborted && historyRef.current.present.id === originProject) {
        clearPlacementFailures(task.assetId, replaceTargetId, { ...task, status: "completed", errorCode: undefined, retryable: false });
      }
    } catch (error) {
      if (signal?.aborted) return;
      const refreshed = await creationClient(originProject).refresh().catch(() => undefined);
      if (assetBoundOnCanvas(refreshed, task.assetId, replaceTargetId, priorItemIds)) {
        if (historyRef.current.present.id === originProject) {
          clearPlacementFailures(task.assetId, replaceTargetId, { ...task, status: "completed", errorCode: undefined, retryable: false });
        }
        return;
      }
      notify(t("canvas.linked.placement") + " " + errorMessage(error));
      if (historyRef.current.present.id === originProject) {
        merge([{ ...task, status: "failed", errorCode: "placement", retryable: false, replaceTargetId, retryApply, retrying: false }]);
      }
    }
  }

  async function runPending(task: MediaTask, originProject: string) {
    const entry = pending.current.get(task.importId);
    if (!entry || entry.running) return;
    if (entry.signal?.aborted) {
      pending.current.delete(task.importId);
      return;
    }
    entry.running = true;
    try {
      await runPlacement(task, originProject, entry.apply, entry.replaceTargetId, entry.signal, entry.retryApply);
    } finally {
      if (pending.current.get(task.importId) === entry)
        pending.current.delete(task.importId);
    }
  }

  async function retryPlacement(task: TaskItem) {
    if (!task.retryApply || task.retrying || !current()) return;
    const originProject = project;
    const retryApply = task.retryApply;
    const nextController = task.replaceTargetId ? new AbortController() : undefined;
    if (task.replaceTargetId) supersedeTarget(task.replaceTargetId, nextController);
    merge([{ ...task, retrying: true }]);
    if (!creationClient(originProject).snapshot?.assets.some((asset) => asset.id === task.assetId)) {
      await creationClient(originProject).refresh().catch(() => {});
    }
    await runPlacement(
      task,
      originProject,
      () => retryApply(nextController?.signal),
      task.replaceTargetId,
      nextController?.signal,
      retryApply,
    );
  }

  function supersedeTarget(targetId: string, nextController?: AbortController, keepImportIds?: Set<string>) {
    const slot = slotOf(targetId);
    slot.controller.abort();
    slot.controller = nextController ?? new AbortController();
    const superseded: MediaTask[] = [];
    for (const [id, entry] of pending.current) {
      if (entry.replaceTargetId !== targetId || keepImportIds?.has(id)) continue;
      pending.current.delete(id);
      superseded.push(tasksRef.current.find((item) => item.importId === id) ?? entry.task);
    }
    if (!superseded.length) return;
    const cancelledIds = new Set(superseded.map((task) => task.importId));
    setTasks((previous) => previous.flatMap((task) => {
      if (!cancelledIds.has(task.importId)) return [task];
      if (task.status === "registered") return [];
      if (active(task) || task.retryable) {
        return [{ ...task, status: "cancelled", errorCode: undefined, retryable: false }];
      }
      return [task];
    }));
    void reconcileLateLinkedSelection(
      superseded,
      (id) => request(base + "/linked-imports/" + id, { method: "DELETE" }),
      () => creationClient(project).refresh(),
    );
  }

  useEffect(() => {
    const controller = new AbortController();
    projectAbort.current = controller;
    return () => {
      controller.abort();
      for (const slot of targetSlots.current.values()) {
        slot.controller.abort();
        slot.gate?.open();
      }
      targetSlots.current.clear();
      for (const [id] of pending.current) {
        void request(base + "/linked-imports/" + id, { method: "DELETE" }).catch(() => {});
      }
      pending.current.clear();
      for (const id of observed.current) {
        void request(base + "/linked-imports/" + id, { method: "DELETE" }).catch(() => {});
      }
      observed.current.clear();
      setTasks([]);
      setCopy(false);
    };
  }, [project]);

  useEffect(() => {
    if (!enabled || !busy) return;
    let stopped = false;
    let timer: number;
    const poll = async () => {
      try {
        const latest = await request<MediaTask[]>(base + "/linked-imports");
        if (stopped || !current()) return;
        if ([...unresolvedSelections.values()].some((entry) => entry.originBase === base && !entry.inFlight)) {
          void reconcileUnresolvedList(base, latest);
        }
        const relevant = latest.filter((task) => pending.current.has(task.importId) || observed.current.has(task.importId));
        const completedPending = relevant.filter(
          (task) => pending.current.has(task.importId) && task.status === "completed" && !pending.current.get(task.importId)?.running,
        );
        const completedObserved = relevant.filter(
          (task) => !pending.current.has(task.importId) && observed.current.has(task.importId) &&
            (task.status === "completed" || task.status === "registered"),
        );
        if (completedPending.length || completedObserved.length) {
          await creationClient(project).refresh();
          for (const task of completedPending) {
            if (stopped || !current()) return;
            const entry = pending.current.get(task.importId);
            if (!entry || entry.running) continue;
            if (entry.replaceTargetId) void runPending(task, project);
            else await runPending(task, project);
          }
          if (!stopped && current() && completedObserved.length) {
            for (const task of completedObserved) {
              if (task.status === "completed") observed.current.delete(task.importId);
            }
            merge(completedObserved);
          }
        }
        const nonCompleted = relevant.filter((task) =>
          pending.current.has(task.importId)
            ? task.status !== "completed"
            : task.status !== "completed" && task.status !== "registered",
        );
        if (!stopped && current() && nonCompleted.length) merge(nonCompleted);
        for (const task of nonCompleted) {
          if (task.status !== "cancelled" && (task.status !== "failed" || task.retryable)) continue;
          pending.current.delete(task.importId);
          observed.current.delete(task.importId);
        }
      } catch (error) {
        if (!stopped) notify(errorMessage(error));
      }
      if (!stopped) timer = window.setTimeout(poll, 500);
    };
    void poll();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [project, busy, enabled]);

  useEffect(() => {
    const prev = lastSweepContext.current;
    lastSweepContext.current = { project, visible };
    if (!prev || prev.project !== project || (!prev.visible && visible)) {
      for (const entry of unresolvedSelections.values()) {
        if (!entry.inFlight) entry.nextCheckAt = 0;
      }
    }
    if (!enabled || !unresolvedSelections.size) return;
    let stopped = false;
    let timer: number | undefined;
    const sweep = async () => {
      const now = Date.now();
      pruneUnresolvedSelections(now);
      if (!unresolvedSelections.size) return;
      const due = new Map<string, UnresolvedSelection[]>();
      for (const entry of unresolvedSelections.values()) {
        if (entry.inFlight || entry.nextCheckAt > now) continue;
        const list = due.get(entry.originBase) ?? [];
        list.push(entry);
        due.set(entry.originBase, list);
      }
      for (const [originBase, entries] of due) {
        if (stopped) return;
        for (const entry of entries) entry.inFlight = true;
        try {
          const serverTasks = await request<MediaTask[]>(originBase + "/linked-imports");
          for (const entry of entries) entry.inFlight = false;
          await reconcileUnresolvedList(originBase, serverTasks);
        } catch {
          for (const entry of entries) {
            entry.inFlight = false;
            entry.backoffMs = Math.min(entry.backoffMs * 2, 30_000);
            entry.nextCheckAt = Date.now() + entry.backoffMs;
          }
        }
      }
      pruneUnresolvedSelections(Date.now());
      if (!stopped && unresolvedSelections.size) {
        const delay = Math.max(
          50,
          Math.min(...[...unresolvedSelections.values()].map((entry) => Math.max(0, entry.nextCheckAt - Date.now()))),
        );
        timer = window.setTimeout(() => { void sweep(); }, delay);
      }
    };
    void sweep();
    return () => {
      stopped = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [enabled, project, visible, unresolvedTick]);

  async function start(
    files: File[] | undefined,
    options: Pick<MediaSelection, "expectedKind" | "multiple"> & { replaceTargetId?: string },
    apply: Placement,
    signal?: AbortSignal,
  ) {
    const originProject = project;
    const originBase = base;
    const originVersion = projectInstallVersion.current;
    const projectSignal = projectAbort.current.signal;
    const { replaceTargetId, ...selectionOptions } = options;
    const slot = replaceTargetId ? slotOf(replaceTargetId) : undefined;
    const priorController = slot?.controller;
    const stale = () => Boolean(
      signal?.aborted ||
      projectSignal.aborted ||
      projectInstallVersion.current !== originVersion ||
      historyRef.current.present.id !== originProject ||
      (slot && slot.controller !== priorController),
    );
    if (stale()) return;
    const selectionId = crypto.randomUUID();
    let reconciled = false;
    const reconcileLostSelection = async () => {
      if (reconciled) return;
      reconciled = true;
      const delays = [0, 250, 750];
      let orphans: MediaTask[] = [];
      for (const waitMs of delays) {
        if (waitMs > 0) await new Promise((resolve) => window.setTimeout(resolve, waitMs));
        try {
          const serverTasks = await request<MediaTask[]>(originBase + "/linked-imports");
          orphans = serverTasks.filter((task) => task.selectionId === selectionId);
          if (orphans.length) break;
        } catch {
          continue;
        }
      }
      if (!orphans.length) {
        rememberUnresolved({ selectionId, originProject, originBase, stale });
        return;
      }
      await settleLostOrphans(orphans, originProject, originBase, stale);
    };
    const input = { project: originProject, session: sessionId, selectionId, ...selectionOptions };
    const held = replaceTargetId ? hold(replaceTargetId) : undefined;
    try {
      const result = await (files ? desktop!.dropLinkedMedia!(input, files) : desktop!.selectLinkedMedia!(input));
      if (stale()) {
        if (result?.tasks?.length) {
          void reconcileLateLinkedSelection(
            result.tasks,
            (id) => request(originBase + "/linked-imports/" + id, { method: "DELETE" }),
            () => creationClient(originProject).refresh(),
          );
        } else if (!result?.tasks) {
          void reconcileLostSelection();
        }
        return;
      }
      if (!result?.tasks) {
        await reconcileLostSelection();
        throw new Error(reason(t, result?.errorCode));
      }
      if (!result.tasks.length) return;
      const nextController = replaceTargetId ? new AbortController() : undefined;
      if (replaceTargetId) {
        supersedeTarget(replaceTargetId, nextController, new Set(result.tasks.map((task) => task.importId)));
      }
      result.tasks.forEach((task, index) => pending.current.set(task.importId, {
        task,
        apply: () => apply(task, index, nextController?.signal, false),
        retryApply: (retrySignal) => apply(task, index, retrySignal, true),
        replaceTargetId,
        signal: nextController?.signal,
      }));
      merge(result.tasks);
      setPanel("assets");
      return true;
    } catch (error) {
      if (!reconciled) await reconcileLostSelection();
      if (!stale()) notify(errorMessage(error));
    } finally {
      if (held) unhold(held);
    }
  }

  async function change(task: MediaTask, retry: boolean) {
    const originProject = project;
    const originBase = base;
    const originVersion = projectInstallVersion.current;
    const projectSignal = projectAbort.current.signal;
    const trackedPending = pending.current.get(task.importId);
    const isFresh = () =>
      !projectSignal.aborted &&
      projectInstallVersion.current === originVersion &&
      historyRef.current.present.id === originProject;
    try {
      const next = await request<MediaTask>(originBase + "/linked-imports/" + task.importId + (retry ? "/retry" : ""),
        { method: retry ? "POST" : "DELETE" });
      if (retry && (!isFresh() || (trackedPending && pending.current.get(task.importId) !== trackedPending))) {
        void reconcileLateLinkedSelection(
          [next],
          (id) => request(originBase + "/linked-imports/" + id, { method: "DELETE" }),
          () => creationClient(originProject).refresh(),
        );
        return;
      }
      if (!retry && (next.status === "cancelled" || next.status === "failed")) {
        pending.current.delete(task.importId);
        observed.current.delete(task.importId);
      }
      if (isFresh()) {
        if (retry && !pending.current.has(task.importId) &&
          (active(next) || (next.status === "failed" && next.retryable))) {
          observed.current.add(task.importId);
        }
        merge([next]);
      }
    } catch (error) {
      if (isFresh()) notify(errorMessage(error));
    }
  }
  return {
    enabled, copy, setCopy, tasks, visible, start, change,
    supersedeTarget, commitTarget, retryPlacement, clearPlacementFailure,
  };
}

function Preview({ task, project, t }: { task: MediaTask; project: string; t: Translate }) {
  const [url, setUrl] = useState<string>();
  const [failed, setFailed] = useState(false);
  const position = useRef(0);
  const mediaRef = useRef<HTMLMediaElement | null>(null);
  useEffect(() => {
    let live = true;
    setFailed(false);
    setUrl(undefined);
    const bridge = window.opendirectorDesktop!;
    const read = async () => {
      if (task.preview && task.previewId) return bridge.importPreview!(project, sessionId, task.importId, task.previewId);
      if (task.status !== "completed") return;
      const client = creationClient(project);
      const asset = client.snapshot.assets.find((a) => a.id === task.assetId);
      if (!asset) return;
      return asset.kind === "image" ? client.mediaUrl(asset.id) : bridge.videoPlayback!(project, asset.id, asset.revision);
    };
    void read().then((value) => { if (live) setUrl(value); }, () => { if (live) setFailed(true); });
    return () => {
      live = false;
      const media = mediaRef.current;
      if (media) {
        media.removeAttribute("src");
        media.load();
      }
    };
  }, [project, task.importId, task.status, task.preview, task.previewId]);
  if (failed) return <small>{t("canvas.linked.decode")}</small>;
  if (!url) return null;
  const fail = () => setFailed(true);
  if (task.kind === "image") return <img src={url} alt={task.name} onError={fail} />;
  const Player = task.kind === "audio" ? "audio" : "video";
  return <Player ref={(node) => { mediaRef.current = node; }} src={url} controls preload="metadata" onError={fail}
    onTimeUpdate={(e) => { position.current = e.currentTarget.currentTime; }}
    onLoadedMetadata={(e) => { if (position.current) e.currentTarget.currentTime = position.current; }} />;
}

export function LinkedMediaPanel({ rt, readOnly }: { rt: WorkspaceRuntime; readOnly: boolean }) {
  const { t, notify, doc, single } = rt;
  const project = doc.id;
  const { tasks, copy, setCopy, change, retryPlacement, clearPlacementFailure } = rt.linkedMedia;
  const tasksRef = useRef(tasks);
  tasksRef.current = tasks;
  const lastPollError = useRef("");
  const base = creationPath(project) + "/linked-media";
  const [preview, setPreview] = useState<string>();
  const [links, setLinks] = useState<Original[]>([]);
  const [verifyingIds, setVerifyingIds] = useState<Record<string, boolean>>({});
  const [refreshTick, setRefreshTick] = useState(0);
  const verifying = links.some((link) => link.status === "verifying");
  const [changes, setChanges] = useState<Record<string, MediaChange>>({});
  const applying = Object.values(changes).filter((v) => ["queued", "running"].includes(v.status));
  const revision = tasks.filter((v) => v.status === "completed" || v.status === "registered").length;
  const updateOperations = (results: MediaChange[], action?: MediaChange["action"]) => {
    setChanges((prev) => {
      const next = { ...prev };
      for (const item of results) {
        const prevAction = prev[item.assetId]?.operationId === item.operationId ? prev[item.assetId]?.action : undefined;
        next[item.assetId] = { ...item, action: action ?? item.action ?? prevAction };
      }
      return next;
    });
    for (const result of results) {
      const task = tasksRef.current.find((v) => v.assetId === result.assetId && v.status === "registered" && v.retryable);
      if (task && result.status === "succeeded") void change(task, true);
    }
  };
  useEffect(() => {
    let stopped = false;
    let timer: number;
    const reportPollError = (error: unknown) => {
      const message = errorMessage(error);
      if (lastPollError.current !== message) {
        lastPollError.current = message;
        notify(message);
      }
    };
    const load = async () => {
      const settled = await Promise.allSettled(
        applying.map((v) => request<MediaChange>(base + "/operations/" + v.operationId)),
      );
      if (stopped) return;
      const updates: MediaChange[] = [];
      const expired: string[] = [];
      for (let i = 0; i < settled.length; i += 1) {
        const outcome = settled[i]!;
        if (outcome.status === "fulfilled") updates.push(outcome.value);
        else if (outcome.reason instanceof ApiError && outcome.reason.status === 404) expired.push(applying[i]!.assetId);
        else reportPollError(outcome.reason);
      }
      if (expired.length) {
        setChanges((prev) => {
          const next = { ...prev };
          for (const id of expired) delete next[id];
          return next;
        });
      }
      if (updates.length) updateOperations(updates);
      try {
        const current = await request<Original[]>(base);
        if (stopped) return;
        lastPollError.current = "";
        setLinks(current);
        const snapshot = creationClient(project).snapshot;
        if (snapshot && current.some((link) => !snapshot.assets.some((a) => a.id === link.assetId))) {
          void creationClient(project).refresh().catch(() => {});
        }
      } catch (error) {
        if (!stopped) reportPollError(error);
      }
      if (!stopped) timer = window.setTimeout(load, applying.length || verifying ? 800 : 5000);
    };
    void load();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [base, project, revision, applying.map((v) => v.operationId).join(), verifying, refreshTick]);
  const run = async (list: Original[], action: "consolidate" | "file" | "folder") => {
    try {
      const targets = list.map(target);
      const value = action === "consolidate"
        ? await request<MediaChange>(base + "/consolidate", json("POST", targets[0]))
        : await window.opendirectorDesktop!.relinkMedia!({ project, session: sessionId,
            ...(action === "folder" ? { targets } : targets[0]!) });
      if (!value) return;
      if (!Array.isArray(value) && !("operationId" in value)) throw new Error(reason(t, value.errorCode));
      const results = Array.isArray(value) ? value : [value];
      updateOperations(results, action);
    } catch (error) { notify(errorMessage(error)); }
  };
  const client = creationClient(project);
  const missing = links.filter((link) => !["online", "verifying", "unverified"].includes(link.status));
  const verify = async (id: string) => {
    setVerifyingIds((prev) => ({ ...prev, [id]: true }));
    setRefreshTick((n) => n + 1);
    try {
      const result = await fetch(`/api${creationPath(project)}/assets/${id}/content?retryVerification=true`, {
        headers: { ...headers, Range: "bytes=0-0" }, cache: "no-store",
      });
      if (!result.ok) throw await responseError(result);
      await result.body?.cancel();
    } catch (error) { notify(errorMessage(error)); }
    finally {
      setVerifyingIds((prev) => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
      setRefreshTick((n) => n + 1);
    }
  };
  return <section className="cw-linked">
    <p>{t("canvas.linked.copyHint")}</p>
    <label><input type="checkbox" disabled={readOnly} checked={copy}
      onChange={(event) => setCopy(event.target.checked)} /> {t("canvas.linked.copy")}</label>
    {tasks.filter((task) => task.status !== "completed" || preview === task.importId).map((task) =>
      <div key={task.importId}>
        <strong>{task.name}</strong>
        {task.status !== "completed" && <small>{active(task) && task.status !== "preparing"
          ? t("canvas.linked.registering") : reason(t, task.status === "registered" ? task.status : task.errorCode ?? task.status)}</small>}
        {task.metadata && active(task) && <progress max={task.metadata.size} value={task.bytesRead} />}
        {preview === task.importId && <Preview task={task} project={project} t={t} />}
        {(task.preview || preview === task.importId) && <button onClick={() => setPreview(
          preview === task.importId ? undefined : task.importId)}>{t("canvas.linked.preview")}</button>}
        {!readOnly && ["preparing", "ready"].includes(task.status) &&
          <button onClick={() => void change(task, false)}>{t("canvas.linked.cancel")}</button>}
        {!readOnly && (task.retryable || Boolean(task.retryApply)) && <button disabled={Boolean(task.retrying)}
          onClick={() => void (task.retryApply ? retryPlacement(task) : change(task, true))}>{t("canvas.linked.retry")}</button>}
      </div>)}
    {!!links.length && <h3>{t("canvas.linked.linked")}</h3>}
    {!!missing.length && <button disabled={readOnly || !!applying.length}
      onClick={() => void run(missing, "folder")}>{t("canvas.linked.folder")}</button>}
    {links.map((link) => {
      const asset = client.snapshot?.assets.find((a) => a.id === link.assetId);
      const task = tasks.find((v) => v.assetId === link.assetId);
      const { visible, status, error, mismatch, busy } = linkedOriginalState(link.status, task, changes[link.assetId]);
      if (!visible || (!asset && task?.status !== "registered")) return null;
      return <div key={link.assetId}>
        <strong>{asset?.name ?? task?.name}</strong>
        <small>{reason(t, status)}</small>
        {(error || link.errorCode) && <small>{mismatch
          ? t("canvas.linked.mismatch")
          : t("canvas.linked.operationError", { reason: reason(t, error ?? link.errorCode) })}</small>}
        {link.status === "verifying" && <progress max={asset?.metadata.size ?? task?.metadata?.size} value={link.bytesRead} />}
        {link.status === "unverified" && <button disabled={busy || !!verifyingIds[link.assetId]}
          onClick={() => void verify(link.assetId)}>{t("canvas.linked.retry")}</button>}
        <button disabled={readOnly || busy} onClick={() => void run([link], "file")}>{t("canvas.linked.relink")}</button>
        {asset && link.status === "online" && task?.status !== "registered" && <>
          <button disabled={readOnly || busy} onClick={() => void run([link], "consolidate")}>{t("canvas.linked.consolidate")}</button>
          <button disabled={readOnly} onClick={() => void rt.importCanvasResource({
            ...assetReference(asset), title: asset.name, mimeType: asset.metadata.mimeType,
            src: assetSource(project, asset.id),
          }).then(() => clearPlacementFailure(link.assetId), (error: unknown) => notify(errorMessage(error)))}>{t("canvas.linked.add")}</button>
        </>}
        {single?.data.backendAssetId === link.assetId && link.status === "content_changed" &&
          <button disabled={readOnly} onClick={() => rt.openFilePicker(single.id)}>{t("canvas.linked.replace")}</button>}
      </div>;
    })}
  </section>;
}
