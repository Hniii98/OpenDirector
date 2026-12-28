import { flushSync } from "react-dom";
import {
  chatDraftDirty,
  chatDraftPending,
  chatDraftConflict,
  settleChatDraft,
  waitChatDraft,
} from "../../../backend/chatDrafts.ts";
import { getEditingState, hasPendingInput, isHandoffLocked, watchPendingInput } from "../../../backend/editSession.ts";
import { writeCanvasDraft } from "../../../backend/workspaceDrafts.ts";
import { workspaceProjection } from "../../../backend/workspace.ts";
import { tNow, type MessageKey } from "../../../i18n/messages.ts";
import { sameCanvasContent } from "../history.ts";
import type { CanvasDocument } from "../../providers/model.ts";
import { getPendingRebase } from "./canvasConflictStore.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

export type HandoffFailureReason = "busy" | "conflict" | "save_failed" | "lease_lost" | "timeout";
export type HandoffPreparation = { ok: true } | { ok: false; reason: HandoffFailureReason };

const KEPT_KEYS: Record<HandoffFailureReason, MessageKey> = {
  busy: "canvas.workspace.handoff.kept.busy",
  timeout: "canvas.workspace.handoff.kept.rejected",
  conflict: "canvas.workspace.handoff.kept.conflict",
  save_failed: "canvas.workspace.handoff.kept.saveFailed",
  lease_lost: "canvas.workspace.handoff.kept.leaseLost",
};

export function handoffKeptMessage(reason: string) {
  const key = KEPT_KEYS[reason as HandoffFailureReason] ?? "canvas.workspace.handoff.kept.rejected";
  return tNow(key);
}

function failureReason(error: unknown, fallback: HandoffFailureReason): HandoffFailureReason {
  const code = typeof error === "object" && error !== null && "code" in error ? String(error.code) : "";
  if (code === "revision_conflict") return "conflict";
  if (code === "session_expired") return "lease_lost";
  return fallback;
}

export async function saveAndPublishCanvas(
  rt: WorkspaceRuntime,
  next: CanvasDocument,
  publish: () => void,
  failureMessage: string,
  saveView = true,
) {
  const canEdit = () => rt.historyRef.current.present.id === next.id &&
    getEditingState(next.id)?.mode !== "preview" && !isHandoffLocked(next.id);
  if (rt.switchPending.current || !canEdit()) throw new Error(failureMessage);
  const release = watchPendingInput(next.id, () => true);
  try {
    rt.invalidateScheduledAutosave();
    if (!(await rt.persist(next, saveView))) throw new Error(rt.saveError.current || failureMessage);
    if (!canEdit()) throw new Error(failureMessage);
    flushSync(publish);
  } finally {
    release();
  }
}

export function workspaceBusy(rt: WorkspaceRuntime) {
  return !rt.ready || hasPendingInput(rt.historyRef.current.present.id) || rt.switchPending.current || rt.switching || rt.projectRenaming ||
    rt.interacting || Boolean(rt.rename || rt.editing || rt.textWindowId || rt.textEditingId) || Boolean(rt.historyRef.current.transaction) ||
    Boolean(rt.pointerGesture.current?.active) || rt.editorSaving.current ||
    Boolean(rt.importAbort.current) || rt.subjectLibraryBusy || rt.historyReplaying;
}

export async function prepareWorkspaceHandoff(rt: WorkspaceRuntime, timeoutMs = 25_000): Promise<HandoffPreparation> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<HandoffPreparation>(resolve => {
    timer = setTimeout(() => {
      controller.abort();
      resolve({ ok: false, reason: "timeout" });
    }, timeoutMs);
  });
  try {
    return await Promise.race([flushWorkspace(rt, controller.signal), timeout]);
  } finally {
    clearTimeout(timer);
  }
}

async function flushWorkspace(rt: WorkspaceRuntime, signal: AbortSignal): Promise<HandoffPreparation> {
  const projectId = rt.historyRef.current.present.id;
  if (workspaceBusy(rt)) return { ok: false, reason: "busy" };
  if (getEditingState(projectId)?.mode !== "edit") return { ok: false, reason: "lease_lost" };
  const conflict = () => getPendingRebase()?.projectId === projectId || chatDraftConflict(projectId);
  if (conflict()) return { ok: false, reason: "conflict" };

  const projection = workspaceProjection(projectId);
  const canvasDirty = () => !projection.baseline ||
    !sameCanvasContent(rt.historyRef.current.present, projection.baseline) ||
    Boolean(rt.saveQueue.current?.busy || rt.saveQueue.current?.inFlight);
  const notesDirty = () => chatDraftDirty(projectId) || chatDraftPending(projectId);

  try {
    const snapshot = rt.historyRef.current.present;
    if (canvasDirty() && !writeCanvasDraft(projectId, snapshot, projection.baseline, rt.saveQueue.current?.activeSave?.snapshot))
      rt.notify(tNow("canvas.workspace.draft.canvasStorageFailed"));
    const saveNotes = async () => {
      await waitChatDraft(projectId);
      signal.throwIfAborted();
      if (chatDraftDirty(projectId)) await settleChatDraft(projectId);
    };
    const [notes, canvas] = await Promise.allSettled([
      notesDirty() ? saveNotes() : undefined,
      canvasDirty() ? rt.persist(snapshot, false, false) : true,
    ]);
    if (getEditingState(projectId)?.mode !== "edit") return { ok: false, reason: "lease_lost" };
    if (conflict()) return { ok: false, reason: "conflict" };
    if (notes.status === "rejected") throw notes.reason;
    if (canvas.status === "rejected") throw canvas.reason;
    if (!canvas.value)
      return { ok: false, reason: rt.saveError.current === tNow("errors.backend.saveConflict") ? "conflict" : "save_failed" };
    if (rt.saveQueue.current?.busy) await rt.saveQueue.current.wait();
  } catch (error) {
    return { ok: false, reason: failureReason(error, "save_failed") };
  }
  if (getEditingState(projectId)?.mode !== "edit") return { ok: false, reason: "lease_lost" };
  if (conflict()) return { ok: false, reason: "conflict" };
  if (workspaceBusy(rt) || canvasDirty() || notesDirty()) return { ok: false, reason: "busy" };
  return { ok: true };
}
