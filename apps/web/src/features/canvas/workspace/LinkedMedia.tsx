import { useEffect, useRef, useState } from "react";
import { ApiError, errorMessage, headers, json, request, responseError, sessionId } from "../../../backend/api.ts";
import { creationClient, creationPath, assetReference } from "../../../backend/creationClient.ts";
import { assetSource } from "../../../backend/assetSource.ts";
import { linkedOriginalState, reconcileLateLinkedSelection } from "../../../desktop.ts";
import type { MediaChange, MediaSelection, MediaTask, RelinkTarget } from "../../../desktop.ts";
import type { Translate } from "../../../i18n/I18nProvider.tsx";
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
      return t(`canvas.linked.${code}`);
    default: return t("canvas.linked.failed");
  }
}

type Placement = (task: MediaTask, index: number) => Promise<void>;
type PendingLinkedEntry = {
  task: MediaTask;
  apply: () => Promise<void>;
  replaceTargetId?: string;
  controller?: AbortController;
  running?: boolean;
};
type TargetFence = {
  openPickers: number;
  active?: AbortController;
  closed?: { promise: Promise<void>; open: () => void };
};
const active = (task: MediaTask) => !task.errorCode && !["completed", "cancelled", "failed"].includes(task.status);

export function useLinkedMedia(rt: WorkspaceRuntime) {
  const project = rt.doc.id;
  const base = creationPath(project);
  const desktop = window.opendirectorDesktop;
  const enabled = !!desktop?.selectLinkedMedia;
  const { t, notify, setPanel, historyRef, projectInstallVersion } = rt;
  const [tasks, setTasks] = useState<MediaTask[]>([]);
  const [copy, setCopy] = useState(false);
  const pending = useRef(new Map<string, PendingLinkedEntry>());
  const targetFences = useRef(new Map<string, TargetFence>());
  const projectAbort = useRef(new AbortController());
  const visible = rt.panel === "assets";
  const busy = tasks.some(active);
  const current = () => historyRef.current.present.id === project;
  const fenceOf = (targetId: string) => {
    let fence = targetFences.current.get(targetId);
    if (!fence) {
      fence = { openPickers: 0 };
      targetFences.current.set(targetId, fence);
    }
    return fence;
  };
  const releaseFence = (fence?: TargetFence) => {
    if (!fence?.closed) return;
    const { open } = fence.closed;
    fence.closed = undefined;
    open();
  };
  const merge = (updates: MediaTask[]) => setTasks((previous) => {
    const byId = new Map(previous.map((task) => [task.importId, task]));
    for (const task of updates) byId.set(task.importId, task);
    return [...byId.values()];
  });

  async function admitTarget(targetId: string, signal?: AbortSignal) {
    for (;;) {
      if (signal?.aborted || projectAbort.current.signal.aborted) return false;
      const closed = targetFences.current.get(targetId)?.closed?.promise;
      if (!closed) return true;
      await new Promise<void>((resolve) => {
        const done = () => {
          signal?.removeEventListener("abort", done);
          projectAbort.current.signal.removeEventListener("abort", done);
          resolve();
        };
        signal?.addEventListener("abort", done, { once: true });
        projectAbort.current.signal.addEventListener("abort", done, { once: true });
        void closed.then(done);
      });
    }
  }

  async function runPending(task: MediaTask, originProject: string) {
    const entry = pending.current.get(task.importId);
    if (!entry || entry.running) return;
    if (entry.controller?.signal.aborted) {
      pending.current.delete(task.importId);
      return;
    }
    entry.running = true;
    try {
      await entry.apply();
      if (!entry.controller?.signal.aborted && historyRef.current.present.id === originProject)
        merge([task]);
    } catch (error) {
      if (!entry.controller?.signal.aborted) {
        notify(t("canvas.linked.placement") + " " + errorMessage(error));
        if (historyRef.current.present.id === originProject)
          merge([{ ...task, status: "failed", retryable: false }]);
      }
    } finally {
      if (pending.current.get(task.importId) === entry)
        pending.current.delete(task.importId);
    }
  }

  function supersedeTarget(targetId: string, nextController?: AbortController, keepImportIds?: Set<string>) {
    const fence = fenceOf(targetId);
    fence.active?.abort();
    fence.active = nextController ?? new AbortController();
    const superseded: MediaTask[] = [];
    for (const [id, entry] of pending.current) {
      if (entry.replaceTargetId !== targetId || keepImportIds?.has(id)) continue;
      entry.controller?.abort();
      pending.current.delete(id);
      superseded.push(entry.task);
    }
    if (!superseded.length) return;
    const cancelledIds = new Set(superseded.map((task) => task.importId));
    setTasks((previous) => previous.map((task) =>
      cancelledIds.has(task.importId) && active(task)
        ? { ...task, status: "cancelled" }
        : task,
    ));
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
      for (const fence of targetFences.current.values()) {
        fence.active?.abort();
        releaseFence(fence);
      }
      targetFences.current.clear();
      for (const [id, entry] of pending.current) {
        entry.controller?.abort();
        void request(base + "/linked-imports/" + id, { method: "DELETE" }).catch(() => {});
      }
      pending.current.clear();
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
        const relevant = latest.filter((task) => pending.current.has(task.importId));
        const completed = relevant.filter(
          (task) => task.status === "completed" && !pending.current.get(task.importId)?.running,
        );
        if (completed.length) {
          await creationClient(project).refresh();
          for (const task of completed) {
            if (stopped || !current()) return;
            const entry = pending.current.get(task.importId);
            if (!entry || entry.running) continue;
            if (entry.replaceTargetId) void runPending(task, project);
            else await runPending(task, project);
          }
        }
        const nonCompleted = relevant.filter((task) => task.status !== "completed");
        if (!stopped && current() && nonCompleted.length) merge(nonCompleted);
        for (const task of nonCompleted) {
          if (task.status !== "cancelled") continue;
          const entry = pending.current.get(task.importId);
          entry?.controller?.abort();
          pending.current.delete(task.importId);
        }
      } catch (error) {
        if (!stopped) notify(errorMessage(error));
      }
      if (!stopped) timer = window.setTimeout(poll, 500);
    };
    void poll();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [project, busy, enabled]);

  async function start(
    files: File[] | undefined,
    options: Pick<MediaSelection, "expectedKind" | "multiple"> & { replaceTargetId?: string },
    apply: Placement,
    signal?: AbortSignal,
    placementController?: AbortController,
  ) {
    const originProject = project;
    const originBase = base;
    const originVersion = projectInstallVersion.current;
    const projectSignal = projectAbort.current.signal;
    const { replaceTargetId, ...selectionOptions } = options;
    const fence = replaceTargetId ? fenceOf(replaceTargetId) : undefined;
    const priorActive = fence?.active;
    const stale = () => Boolean(
      signal?.aborted ||
      placementController?.signal.aborted ||
      projectSignal.aborted ||
      projectInstallVersion.current !== originVersion ||
      historyRef.current.present.id !== originProject ||
      (fence && fence.active !== priorActive),
    );
    if (stale()) return;
    const input = { project: originProject, session: sessionId, ...selectionOptions };
    if (fence) {
      fence.openPickers += 1;
      if (!fence.closed) {
        let open!: () => void;
        const promise = new Promise<void>((resolve) => { open = resolve; });
        fence.closed = { promise, open };
      }
    }
    try {
      const result = await (files ? desktop!.dropLinkedMedia!(input, files) : desktop!.selectLinkedMedia!(input));
      if (stale()) {
        if (result?.tasks?.length) {
          void reconcileLateLinkedSelection(
            result.tasks,
            (id) => request(originBase + "/linked-imports/" + id, { method: "DELETE" }),
            () => creationClient(originProject).refresh(),
          );
        }
        return;
      }
      if (!result?.tasks) throw new Error(reason(t, result?.errorCode));
      if (!result.tasks.length) return;
      if (replaceTargetId) {
        supersedeTarget(replaceTargetId, placementController, new Set(result.tasks.map((task) => task.importId)));
      }
      result.tasks.forEach((task, index) => pending.current.set(task.importId, {
        task,
        apply: () => apply(task, index),
        replaceTargetId,
        controller: placementController,
      }));
      merge(result.tasks);
      setPanel("assets");
      return true;
    } catch (error) {
      if (!stale()) notify(errorMessage(error));
    } finally {
      if (fence) {
        fence.openPickers = Math.max(0, fence.openPickers - 1);
        if (fence.openPickers === 0) releaseFence(fence);
      }
    }
  }

  async function change(task: MediaTask, retry: boolean) {
    const originProject = project;
    const originVersion = projectInstallVersion.current;
    const projectSignal = projectAbort.current.signal;
    const isFresh = () =>
      !projectSignal.aborted &&
      projectInstallVersion.current === originVersion &&
      historyRef.current.present.id === originProject;
    try {
      const next = await request<MediaTask>(base + "/linked-imports/" + task.importId + (retry ? "/retry" : ""),
        { method: retry ? "POST" : "DELETE" });
      if (isFresh()) merge([next]);
    } catch (error) {
      if (isFresh()) notify(errorMessage(error));
    }
  }
  return { enabled, copy, setCopy, tasks, visible, start, change, supersedeTarget, admitTarget };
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
  const { tasks, copy, setCopy, change } = rt.linkedMedia;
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
        {!readOnly && task.retryable && <button onClick={() => void change(task, true)}>{t("canvas.linked.retry")}</button>}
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
          })}>{t("canvas.linked.add")}</button>
        </>}
        {single?.data.backendAssetId === link.assetId && link.status === "content_changed" &&
          <button disabled={readOnly} onClick={() => rt.openFilePicker(single.id)}>{t("canvas.linked.replace")}</button>}
      </div>;
    })}
  </section>;
}
