import { ApiError, clientPartitionId } from "./api.ts";
import { clearReloadMarker, markDraftStale, staleOnReload } from "./draftStorage.ts";
import { tNow, type MessageKey } from "../i18n/messages.ts";
import { saveChatDraft, type ChatDraft, type Conversation } from "./chat.ts";

type Backup = {
  generation: string;
  projectId: string;
  clientId: string;
  draft: ChatDraft;
  base?: ChatDraft;
  pendingEdits?: (keyof ChatDraft)[];
  stale?: boolean;
};

type DraftState = {
  value: Conversation;
  submitted: boolean;
  session: { saved?: ChatDraft; controller: AbortController };
  backup?: Backup;
  conflict?: boolean;
};

const latest = new Map<string, DraftState>();
const pending = new Map<string, Promise<void>>();
const memoryOnly = new Map<string, { record: Backup; prior?: string }>();
const writerKey = "opendirector.chatDraftWriter.v1";

function writerFromName(name: unknown) {
  return typeof name === "string" && name ? name : "";
}

function writeWriterName(target: Window, id: string) {
  try {
    if (typeof target.name !== "string") return false;
    target.name = id;
    return true;
  } catch {
    return false;
  }
}

function sessionWriter() {
  try {
    return globalThis.sessionStorage?.getItem(writerKey) ?? "";
  } catch {
    return "";
  }
}

function storeSessionWriter(id: string) {
  try {
    const storage = globalThis.sessionStorage;
    if (!storage) return false;
    storage.setItem(writerKey, id);
    return true;
  } catch {
    return false;
  }
}

export const draftWriterId = (() => {
  let target: Window | undefined;
  try {
    target = globalThis.window;
  } catch {
    target = undefined;
  }
  if (target) {
    const existing = writerFromName(target.name);
    if (existing) {
      storeSessionWriter(existing);
      return existing;
    }
    const id = crypto.randomUUID();
    if (writeWriterName(target, id)) {
      storeSessionWriter(id);
      return id;
    }
  }
  const existing = sessionWriter();
  if (existing) return existing;
  const id = crypto.randomUUID();
  if (storeSessionWriter(id)) return id;
  return "";
})();

/**
 * The draft endpoint validates strictly and rejects unknown members, so send
 * the fields it owns instead of forwarding whatever the view happens to hold.
 * `activeTurnId` in particular is only present on a conversation read while a
 * reply is running; echoing it back made every autosave fail with a 422.
 */
export function draftOf(value: Conversation): ChatDraft {
  return {
    conversationId: value.conversationId,
    clientId: clientPartitionId,
    draft: value.draft,
    draftContent: value.draftContent,
    assets: value.assets,
    thinking: value.thinking,
    builtinModelThinking: value.builtinModelThinking,
    modelSelections: value.modelSelections,
    ...(value.automaticImageSelection === undefined ? {} : { automaticImageSelection: value.automaticImageSelection }),
    runtime: value.runtime,
    runtimeModel: value.runtimeModel,
    harnessModels: value.harnessModels,
    skills: value.skills,
  };
}

function backupKey(projectId: string, conversationId: string) {
  return `opendirector.chatDraft.v1:${clientPartitionId}:${projectId}:${conversationId}${draftWriterId ? `:${draftWriterId}` : ""}`;
}

function readBackup(projectId: string, conversationId?: string): Backup | undefined {
  if (!conversationId) return;
  const key = backupKey(projectId, conversationId);
  return memoryOnly.get(key)?.record ?? readStoredBackup(key, projectId, conversationId);
}

function readStoredBackup(key: string, projectId: string, conversationId: string) {
  try {
    const raw = globalThis.localStorage?.getItem(key);
    if (!raw) return;
    const record: Backup = JSON.parse(raw);
    const valid = (item: ChatDraft) => item?.conversationId === conversationId &&
      item.clientId === clientPartitionId && typeof item.draft === "string" &&
      item.modelSelections && typeof item.modelSelections === "object" &&
      Array.isArray(item.assets) && (item.draftContent == null || Array.isArray(item.draftContent));
    if (record.projectId === projectId && record.clientId === clientPartitionId &&
        typeof record.generation === "string" && (!record.pendingEdits || Array.isArray(record.pendingEdits)) &&
        valid(record.draft) && (!record.base || valid(record.base))) {
      if (staleOnReload(key, record.generation)) record.stale = true;
      return record;
    }
  } catch {
  }
}

export function readChatDraftBackup(projectId: string, conversationId?: string) {
  return readBackup(projectId, conversationId)?.draft;
}

function store(record: Backup, previous?: Backup) {
  const key = backupKey(record.projectId, record.draft.conversationId!);
  try {
    globalThis.localStorage.setItem(key, JSON.stringify({ ...record, stale: false }));
    clearReloadMarker(key);
    memoryOnly.delete(key);
  } catch {
    const fallback = memoryOnly.get(key);
    const prior = fallback ? fallback.prior : previous?.generation;
    if (prior) markDraftStale("localStorage", key, prior);
    memoryOnly.set(key, { record, prior });
  }
}

function remove(record?: Backup) {
  if (!record) return;
  const id = record.draft.conversationId!;
  const key = backupKey(record.projectId, id);
  const fallback = memoryOnly.get(key);
  if (fallback && fallback.record.generation !== record.generation) return false;
  const generation = fallback ? fallback.prior : record.generation;
  if (generation && readStoredBackup(key, record.projectId, id)?.generation === generation) {
    try {
      globalThis.localStorage.removeItem(key);
      clearReloadMarker(key);
    } catch {
      markDraftStale("localStorage", key, generation);
      return false;
    }
  }
  memoryOnly.delete(key);
  return true;
}

const fields = [
  ["draft", "draftContent", "assets", "skills"],
  ["thinking"], ["builtinModelThinking"], ["modelSelections"], ["automaticImageSelection"],
  ["runtime", "runtimeModel", "harnessModels"],
] as const;

function fieldSignature(value: ChatDraft, group: readonly (keyof ChatDraft)[]) {
  return JSON.stringify(group.map(key => value[key]));
}

function reconcile(server: Conversation, { draft, base, pendingEdits, stale }: Backup, preferLocal = false) {
  if (stale && !preferLocal) return;
  const merged = { ...server };
  for (const group of fields) {
    const local = fieldSignature(draft, group);
    const remote = fieldSignature(server, group);
    const original = base && fieldSignature(base, group);
    if (local === remote || (local === original && !pendingEdits?.includes(group[0]))) continue;
    if (!preferLocal && original !== remote) return;
    for (const key of group) Object.assign(merged, { [key]: draft[key] });
  }
  return merged;
}

export function stopDraftWrites(projectId: string) {
  latest.get(projectId)?.session.controller.abort();
}

export function primeChatDraft(projectId: string, saved: Conversation): Conversation {
  stopDraftWrites(projectId);
  const backup = readBackup(projectId, saved.conversationId);
  const restored = backup ? reconcile(saved, backup) : saved;
  const value = restored ?? saved;
  const session = { saved: draftOf(saved), controller: new AbortController() };
  latest.set(projectId, { value, session, submitted: false, backup, conflict: !restored });
  return value;
}

export function chatDraftConflict(projectId: string) {
  return !!latest.get(projectId)?.conflict;
}

export function conflictingChatDraft(projectId: string) {
  const current = latest.get(projectId);
  return current?.conflict ? current.backup?.draft : undefined;
}

export function chatDraftConflictMessage(projectId: string): MessageKey {
  return latest.get(projectId)?.backup?.stale ? "assistant.draft.olderBackup" : "assistant.draft.conflict";
}

export function chatDraftMemoryOnly(projectId: string) {
  const cid = latest.get(projectId)?.value.conversationId;
  return !!cid && memoryOnly.has(backupKey(projectId, cid));
}

export function resolveChatDraft(projectId: string, preferLocal: boolean) {
  const entry = latest.get(projectId);
  if (!entry?.conflict || !entry.backup ||
      entry.backup.generation !== readBackup(projectId, entry.value.conversationId)?.generation) return;
  if (!preferLocal && !remove(entry.backup)) return;
  entry.conflict = false;
  if (preferLocal) {
    const value = reconcile(entry.value, entry.backup, true)!;
    rememberChat(projectId, value);
    return value;
  }
  entry.backup = undefined;
  return entry.value;
}

const signature = (value: Conversation | undefined) => value ? JSON.stringify(draftOf(value)) : "";

export function rememberChat(projectId: string, value: Conversation) {
  const previous = latest.get(projectId);
  if (previous?.value === value) return;
  if (previous && signature(previous.value) === signature(value)) {
    previous.value = value;
    return;
  }
  const same = previous && previous.value.conversationId === value.conversationId;
  if (same && previous.conflict) return;
  const session: DraftState["session"] = same ? previous.session : { controller: new AbortController() };
  const draft = draftOf(value);
  const next: DraftState = { value, session, submitted: false };
  if (draft.conversationId && (pending.has(projectId) || signature(value) !== JSON.stringify(session.saved))) {
    next.backup = { projectId, generation: crypto.randomUUID(), clientId: clientPartitionId, draft, base: session.saved };
    if (same && pending.has(projectId)) {
      next.backup.pendingEdits = fields
        .filter(group => previous.backup?.pendingEdits?.includes(group[0]) ||
          fieldSignature(previous.value, group) !== fieldSignature(draft, group))
        .map(group => group[0]);
    }
    store(next.backup, same ? previous.backup : undefined);
  } else if (same) {
    remove(previous.backup);
  }
  latest.set(projectId, next);
}

export function currentChat(projectId: string) {
  return latest.get(projectId)?.value;
}

export function chatDraftDirty(projectId: string) {
  const draft = latest.get(projectId);
  return !!draft && !draft.submitted && signature(draft.value) !== JSON.stringify(draft.session.saved);
}

export function chatDraftPending(projectId: string) {
  return pending.has(projectId);
}

export function waitChatDraft(projectId: string) {
  return pending.get(projectId) ?? Promise.resolve();
}

export function markDraftSubmitted(projectId: string, value: Conversation, accepted?: Conversation) {
  const entry = latest.get(projectId);
  if (entry?.value !== value || entry.conflict) return false;
  entry.submitted = true;
  if (accepted) entry.session.saved = draftOf(accepted);
  remove(entry.backup);
  entry.backup = undefined;
  return true;
}

export async function settleChatDraft(projectId: string): Promise<void> {
  for (;;) {
    const draft = latest.get(projectId);
    await flushChatDraft(projectId);
    if (draft?.session.controller.signal.aborted || latest.get(projectId) === draft) return;
  }
}

export function flushChatDraft(projectId: string, { forSend = false } = {}): Promise<void> {
  const draft = latest.get(projectId);
  if (!draft) return waitChatDraft(projectId);
  if (draft.conflict)
    return Promise.reject(new ApiError(tNow(chatDraftConflictMessage(projectId)), 409, "revision_conflict"));
  const next = waitChatDraft(projectId)
    .catch(() => {})
    .then(async () => {
      const { signal } = draft.session.controller;
      if (signal.aborted || (draft.submitted && !forSend)) return;
      const payload = draftOf(draft.value);
      try {
        await saveChatDraft(projectId, payload, signal);
      } catch (error) {
        if (signal.aborted) return;
        throw error;
      }
      if (signal.aborted || draft.submitted) return;
      draft.session.saved = payload;
      const current = latest.get(projectId);
      if (current === draft) {
        remove(draft.backup);
        draft.backup = undefined;
      } else if (current?.session === draft.session && current.backup &&
                 readBackup(projectId, payload.conversationId)?.generation === current.backup.generation) {
        current.backup.base = payload;
        if (!chatDraftMemoryOnly(projectId)) store(current.backup, current.backup);
      }
      if (forSend) draft.submitted = true;
    });
  pending.set(projectId, next);
  void next
    .finally(() => {
      if (pending.get(projectId) === next) pending.delete(projectId);
    })
    .catch(() => {});
  return next;
}
