import { useEffect, useRef, useState } from "react";
import { errorMessage, headers, json, request, responseError, sessionId } from "../../../backend/api.ts";
import { creationClient, creationPath, assetReference } from "../../../backend/creationClient.ts";
import { assetSource } from "../../../backend/assetSource.ts";
import type { MediaChange, MediaSelection, MediaTask, RelinkTarget } from "../../../desktop.ts";
import type { Translate } from "../../../i18n/I18nProvider.tsx";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

type Original = Omit<RelinkTarget, "operationId"> & {
  status: "online" | "offline" | "unbound" | "unauthorized" | "content_changed" | "storage_unavailable" | "verifying" | "unverified";
  bytesRead?: number;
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
const active = (task: MediaTask) => !task.errorCode && !["completed", "cancelled", "failed"].includes(task.status);

export function useLinkedMedia(rt: WorkspaceRuntime) {
  const project = rt.doc.id;
  const base = creationPath(project);
  const desktop = window.opendirectorDesktop;
  const enabled = !!desktop?.selectLinkedMedia;
  const { t, notify, setPanel, historyRef } = rt;
  const [tasks, setTasks] = useState<MediaTask[]>([]);
  const [copy, setCopy] = useState(false);
  const pending = useRef(new Map<string, () => Promise<void>>());
  const visible = rt.panel === "assets";
  const busy = tasks.some(active);
  const current = () => historyRef.current.present.id === project;
  const merge = (updates: MediaTask[]) => setTasks((previous) => {
    const byId = new Map(previous.map((task) => [task.importId, task]));
    for (const task of updates) byId.set(task.importId, task);
    return [...byId.values()];
  });

  useEffect(() => () => {
    for (const id of pending.current.keys())
      void request(base + "/linked-imports/" + id, { method: "DELETE" }).catch(() => {});
    pending.current.clear();
    setTasks([]);
    setCopy(false);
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
        const completed = relevant.filter((task) => task.status === "completed");
        if (completed.length) {
          await creationClient(project).refresh();
          for (const task of completed) {
            if (stopped || !current()) return;
            const apply = pending.current.get(task.importId);
            pending.current.delete(task.importId);
            if (apply) await apply().catch((error) =>
              notify(t("canvas.linked.placement") + " " + errorMessage(error)));
          }
        }
        if (!stopped && current()) merge(relevant);
        for (const task of relevant)
          if (task.status === "cancelled") pending.current.delete(task.importId);
      } catch (error) {
        if (!stopped) notify(errorMessage(error));
      }
      if (!stopped) timer = window.setTimeout(poll, 500);
    };
    void poll();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [project, busy, enabled]);

  async function start(files: File[] | undefined, options: Pick<MediaSelection, "expectedKind" | "multiple">,
    apply: Placement) {
    const input = { project, session: sessionId, ...options };
    try {
      const result = await (files ? desktop!.dropLinkedMedia!(input, files) : desktop!.selectLinkedMedia!(input));
      if (!current()) return;
      if (!result?.tasks) throw new Error(reason(t, result?.errorCode));
      if (!result.tasks.length) return;
      result.tasks.forEach((task, index) => pending.current.set(task.importId, () => apply(task, index)));
      merge(result.tasks);
      setPanel("assets");
      return true;
    } catch (error) { notify(errorMessage(error)); }
  }

  async function change(task: MediaTask, retry: boolean) {
    try {
      const next = await request<MediaTask>(base + "/linked-imports/" + task.importId + (retry ? "/retry" : ""),
        { method: retry ? "POST" : "DELETE" });
      if (current()) merge([next]);
    } catch (error) { notify(errorMessage(error)); }
  }
  return { enabled, copy, setCopy, tasks, visible, start, change };
}

function Preview({ task, project, t }: { task: MediaTask; project: string; t: Translate }) {
  const [url, setUrl] = useState<string>();
  const [failed, setFailed] = useState(false);
  const position = useRef(0);
  useEffect(() => {
    let live = true;
    setFailed(false);
    setUrl(undefined);
    const bridge = window.opendirectorDesktop!;
    const read = async () => {
      if (task.preview) return bridge.importPreview!(project, sessionId, task.importId);
      if (task.status !== "completed") return;
      const client = creationClient(project);
      const asset = client.snapshot.assets.find((a) => a.id === task.assetId);
      if (!asset) return;
      return asset.kind === "image" ? client.mediaUrl(asset.id) : bridge.videoPlayback!(project, asset.id, asset.revision);
    };
    void read().then((value) => { if (live) setUrl(value); }, () => { if (live) setFailed(true); });
    return () => { live = false; };
  }, [project, task.importId, task.status, task.preview]);
  if (failed) return <small>{t("canvas.linked.decode")}</small>;
  if (!url) return null;
  const fail = () => setFailed(true);
  if (task.kind === "image") return <img src={url} alt={task.name} onError={fail} />;
  const Player = task.kind === "audio" ? "audio" : "video";
  return <Player src={url} controls preload="metadata" onError={fail}
    onTimeUpdate={(e) => { position.current = e.currentTarget.currentTime; }}
    onLoadedMetadata={(e) => { if (position.current) e.currentTarget.currentTime = position.current; }} />;
}

export function LinkedMediaPanel({ rt, readOnly }: { rt: WorkspaceRuntime; readOnly: boolean }) {
  const { t, notify, doc, single } = rt;
  const project = doc.id;
  const { tasks, copy, setCopy, change } = rt.linkedMedia;
  const base = creationPath(project) + "/linked-media";
  const [preview, setPreview] = useState<string>();
  const [links, setLinks] = useState<Original[]>([]);
  const verifying = links.some((link) => link.status === "verifying");
  const [changes, setChanges] = useState<Record<string, MediaChange>>({});
  const applying = Object.values(changes).filter((v) => ["queued", "running"].includes(v.status));
  const revision = tasks.filter((v) => v.status === "completed").length;
  useEffect(() => {
    let stopped = false;
    let timer: number;
    const load = async () => {
      try {
        const results = await Promise.all(applying.map((v) => request<MediaChange>(base + "/operations/" + v.operationId)));
        const current = await request<Original[]>(base);
        if (stopped) return;
        setLinks(current);
        if (results.length) setChanges((prev) => ({ ...prev, ...Object.fromEntries(results.map((v) => [v.assetId, v])) }));
      } catch (error) { if (!stopped) notify(errorMessage(error)); }
      if (!stopped) timer = window.setTimeout(load, applying.length || verifying ? 800 : 5000);
    };
    void load();
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [base, revision, applying.map((v) => v.operationId).join(), verifying]);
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
      setChanges((prev) => ({ ...prev, ...Object.fromEntries(results.map((v) => [v.assetId, v])) }));
    } catch (error) { notify(errorMessage(error)); }
  };
  const client = creationClient(project);
  const missing = links.filter((link) => !["online", "verifying", "unverified"].includes(link.status));
  const verify = async (id: string) => {
    try {
      const result = await fetch(`/api${creationPath(project)}/assets/${id}/content`, {
        headers: { ...headers, Range: "bytes=0-0" }, cache: "no-store",
      });
      if (!result.ok) throw await responseError(result);
      await result.body?.cancel();
    } catch (error) { notify(errorMessage(error)); }
  };
  return <section className="cw-linked">
    <p>{t("canvas.linked.copyHint")}</p>
    <label><input type="checkbox" disabled={readOnly} checked={copy}
      onChange={(event) => setCopy(event.target.checked)} /> {t("canvas.linked.copy")}</label>
    {tasks.filter((task) => task.status !== "completed" || preview === task.importId).map((task) =>
      <div key={task.importId}>
        <strong>{task.name}</strong>
        {task.status !== "completed" && <small>{active(task) && task.status !== "preparing"
          ? t("canvas.linked.registering") : reason(t, task.errorCode ?? task.status)}</small>}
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
      if (!asset || tasks.some((v) => v.assetId === link.assetId && v.status !== "completed")) return null;
      const operation = changes[link.assetId];
      const busy = applying.some((v) => v.assetId === link.assetId);
      return <div key={link.assetId}>
        <strong>{asset.name}</strong>
        <small>{reason(t, busy ? "running" : operation?.errorCode ?? link.status)}</small>
        {link.status === "verifying" && <progress max={asset.metadata.size} value={link.bytesRead} />}
        {link.status === "unverified" && <button disabled={busy} onClick={() => void verify(link.assetId)}>{t("canvas.linked.retry")}</button>}
        <button disabled={readOnly || busy} onClick={() => void run([link], "file")}>{t("canvas.linked.relink")}</button>
        {link.status === "online" && <>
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
