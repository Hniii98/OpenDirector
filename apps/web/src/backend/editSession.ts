import { ApiError, request, rotateSession } from "./api.ts";
import { stopDraftWrites } from "./chatDrafts.ts";
import { tNow, type MessageKey } from "../i18n/messages.ts";

export const idleClaimHeaders: Record<string, string> = globalThis.window?.opendirectorDesktop
  ? {}
  : { "X-OpenDirector-Idle-Claim": "1", "X-OpenDirector-Handoff": "1" };

export type EditHandoffPhase = "pending" | "applied" | "rejected";
export type EditHandoffNotice = {
  id: string;
  fromSession: string;
  toSession: string;
  status: EditHandoffPhase;
  reason?: string;
};
export type EditHandoffPending = { id: string; status: "pending" };
export type EditingState = { mode: "edit" | "preview"; available?: true; handoff?: EditHandoffPending };

const HANDOFF_POLL_MS = 250;
const HANDOFF_TIMEOUT_MS = 35_000;

export function parseEditingState(value: unknown): EditingState {
  if (typeof value === "object" && value !== null && "mode" in value &&
      (value.mode === "edit" || value.mode === "preview")) {
    if (value.mode === "edit") return { mode: "edit" };
    const handoff = "handoff" in value ? value.handoff : undefined;
    if (typeof handoff === "object" && handoff !== null &&
        "id" in handoff && typeof handoff.id === "string" && handoff.id &&
        "status" in handoff && handoff.status === "pending")
      return { mode: value.mode, handoff: { id: handoff.id, status: "pending" } };
    return "available" in value && value.available === true ? { mode: "preview", available: true } : { mode: "preview" };
  }
  throw new TypeError("Invalid editing session response");
}

export function parseEditHandoffNotice(value: unknown): EditHandoffNotice | undefined {
  if (typeof value !== "object" || value === null) return undefined;
  const notice = value as Record<string, unknown>;
  if (typeof notice.id !== "string" || !notice.id ||
      typeof notice.fromSession !== "string" ||
      typeof notice.toSession !== "string" ||
      (notice.status !== "pending" && notice.status !== "applied" && notice.status !== "rejected"))
    return undefined;
  return {
    id: notice.id,
    fromSession: notice.fromSession,
    toSession: notice.toSession,
    status: notice.status,
    ...(typeof notice.reason === "string" && notice.reason ? { reason: notice.reason } : {}),
  };
}

const REASON_KEYS: Record<string, MessageKey> = {
  busy: "canvas.workspace.handoff.reason.busy",
  conflict: "canvas.workspace.handoff.reason.conflict",
  save_failed: "canvas.workspace.handoff.reason.saveFailed",
  lease_lost: "canvas.workspace.handoff.reason.leaseLost",
  timeout: "canvas.workspace.handoff.reason.timeout",
  canceled: "canvas.workspace.handoff.reason.canceled",
  owner_closed: "canvas.workspace.handoff.reason.ownerClosed",
  stale: "canvas.workspace.handoff.reason.stale",
  in_progress: "canvas.workspace.handoff.reason.inProgress",
  superseded: "canvas.workspace.handoff.reason.stale",
};

export function editHandoffReasonKey(reason: string | undefined): MessageKey {
  return (reason && REASON_KEYS[reason]) || "canvas.workspace.handoff.reason.saveFailed";
}

export function editHandoffFailureMessage(reason: string | undefined) {
  return tNow(editHandoffReasonKey(reason));
}

const preparing = new Set<string>();
const pendingInput = new Set<{ projectId: string; check: () => boolean }>();

export function watchPendingInput(projectId: string, check: () => boolean) {
  const input = { projectId, check };
  pendingInput.add(input);
  return () => { pendingInput.delete(input); };
}

export function hasPendingInput(projectId: string) {
  for (const input of pendingInput)
    if (input.projectId === projectId && input.check()) return true;
  return false;
}

export function isHandoffLocked(projectId: string) {
  return preparing.has(projectId);
}

export function lockHandoff(projectId: string) {
  preparing.add(projectId);
  return () => { preparing.delete(projectId); };
}

let current: { projectId: string; state: EditingState } | undefined;
const listeners = new Set<() => void>();

export function subscribeEditingState(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function getEditingState(projectId: string) {
  return current?.projectId === projectId ? current.state : undefined;
}

export function installEditingState(projectId: string, state: EditingState) {
  const previous = getEditingState(projectId);
  if (previous?.mode === state.mode && previous.available === state.available && previous.handoff?.id === state.handoff?.id) return;
  if (previous && previous.mode !== state.mode) stopDraftWrites(projectId);
  current = { projectId, state };
  for (const listener of listeners) listener();
}

export async function readEditingState(projectId: string, init?: RequestInit) {
  return parseEditingState(await request<unknown>(`/creation/projects/${projectId}/edit-session`, {
    headers: idleClaimHeaders, ...init,
  }));
}

export async function claimIdleProject(projectId: string) {
  await rotateSession();
  return parseEditingState(await request<unknown>(`/creation/projects/${projectId}/edit-session/claim-if-free`, {
    method: "POST", headers: idleClaimHeaders, signal: AbortSignal.timeout(10000),
  }));
}

function waitForPoll(milliseconds: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason);
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", cancel);
      resolve();
    }, milliseconds);
    const cancel = () => {
      clearTimeout(timer);
      reject(signal.reason);
    };
    signal.addEventListener("abort", cancel, { once: true });
  });
}

async function readHandoffStatus(
  projectId: string,
  handoffId: string,
  signal: AbortSignal,
): Promise<{ id: string; status: EditHandoffPhase; reason?: string }> {
  const value = await request<unknown>(
    `/creation/projects/${projectId}/edit-session/handoffs/${encodeURIComponent(handoffId)}`,
    { signal },
  );
  if (typeof value !== "object" || value === null ||
      !("status" in value) ||
      (value.status !== "pending" && value.status !== "applied" && value.status !== "rejected"))
    throw new TypeError("Invalid edit handoff response");
  return {
    id: handoffId,
    status: value.status,
    ...("reason" in value && typeof value.reason === "string" ? { reason: value.reason } : {}),
  };
}

export async function confirmEditHandoff(
  projectId: string,
  handoffId: string,
  accepted: boolean,
  reason = "",
) {
  return parseEditingState(await request<unknown>(
    `/creation/projects/${projectId}/edit-session/handoffs/${encodeURIComponent(handoffId)}/confirm`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accepted, reason }),
      signal: AbortSignal.timeout(10_000),
    },
  ));
}

export async function cancelEditHandoff(projectId: string, handoffId: string) {
  await request(
    `/creation/projects/${projectId}/edit-session/handoffs/${encodeURIComponent(handoffId)}`,
    { method: "DELETE", signal: AbortSignal.timeout(5000) },
  ).catch(() => {});
}

const ownershipRequests = new Map<string, Promise<EditingState>>();

async function requestEditingOwnership(projectId: string, firstEdit?: AbortSignal): Promise<EditingState> {
  // Each takeover uses a fresh write identity, even when returning to the same tab.
  await rotateSession();
  firstEdit?.throwIfAborted();
  const state = parseEditingState(await request<unknown>(
    `/creation/projects/${projectId}/edit-session${firstEdit ? "/first-edit" : ""}`,
    { method: "POST", headers: idleClaimHeaders, signal: AbortSignal.timeout(15_000) },
  ));
  if (state.mode === "edit" || !state.handoff) return state;
  const handoffId = state.handoff.id;
  const controller = new AbortController();
  const signal = firstEdit ? AbortSignal.any([firstEdit, controller.signal]) : controller.signal;
  const timeout = setTimeout(() => controller.abort(new DOMException("timeout", "TimeoutError")), HANDOFF_TIMEOUT_MS);
  try {
    for (;;) {
      const status = await readHandoffStatus(projectId, handoffId, signal);
      if (status.status === "applied") return { mode: "edit" as const };
      if (status.status === "rejected")
        throw new ApiError(editHandoffFailureMessage(status.reason), 409,
          `edit_handoff_${status.reason || "rejected"}`, { reason: status.reason });
      await waitForPoll(HANDOFF_POLL_MS, signal);
    }
  } catch (error) {
    await cancelEditHandoff(projectId, handoffId);
    if (error instanceof ApiError && error.code.startsWith("edit_handoff_")) throw error;
    const reason = signal.aborted
      ? (signal.reason?.name === "TimeoutError" ? "timeout" : "canceled")
      : "save_failed";
    if (reason === "canceled") throw error;
    throw new ApiError(editHandoffFailureMessage(reason), 409, `edit_handoff_${reason}`, { reason });
  } finally {
    clearTimeout(timeout);
  }
}

export function takeEditingOwnership(projectId: string, firstEdit?: AbortSignal): Promise<EditingState> {
  const active = ownershipRequests.get(projectId);
  if (active) return active;
  const request = requestEditingOwnership(projectId, firstEdit).finally(() => {
    if (ownershipRequests.get(projectId) === request) ownershipRequests.delete(projectId);
  });
  ownershipRequests.set(projectId, request);
  return request;
}
