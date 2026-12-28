import assert from "node:assert/strict";
import test from "node:test";
import type { Conversation } from "../../../apps/web/src/backend/chat.ts";

const items = new Map<string, string>();
const storage = {
  getItem: (key: string) => items.get(key) ?? null,
  setItem: (key: string, value: string) => items.set(key, value),
  removeItem: (key: string) => items.delete(key),
};
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });
const {
  chatDraftConflict, chatDraftDirty, chatDraftMemoryOnly, flushChatDraft, markDraftSubmitted,
  primeChatDraft, readChatDraftBackup, rememberChat, resolveChatDraft,
} = await import("../../../apps/web/src/backend/chatDrafts.ts");

function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}

function conversation(draft: string): Conversation {
  return {
    conversationId: crypto.randomUUID(), draft, draftContent: null, assets: [], messages: [],
    skills: [], thinking: "auto", modelSelections: { image: "original" },
  };
}

test("a queued save and a stale submission never replace or clear the latest draft on reload", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  const first = { ...saved, draft: "A" };
  const second = { ...saved, draft: "B" };
  const newest = { ...saved, draft: "C" };
  const sent = [deferred(), deferred()];
  const release = [deferred(), deferred()];
  let requests = 0;
  t.mock.method(globalThis, "fetch", async () => {
    const index = requests++;
    sent[index].resolve();
    await release[index].promise;
    return Response.json({});
  });
  primeChatDraft(project, saved);
  rememberChat(project, first);
  const a = flushChatDraft(project);
  await sent[0].promise;
  rememberChat(project, second);
  const b = flushChatDraft(project);
  rememberChat(project, newest);
  release[0].resolve();
  await sent[1].promise;
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "C");
  markDraftSubmitted(project, first);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "C");
  assert.equal(primeChatDraft(project, first).draft, "C");
  release[1].resolve();
  await Promise.all([a, b]);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "C");
  assert.ok(chatDraftDirty(project));
});

test("a pending retry acknowledgement marks only the current draft and keeps newer input recoverable", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  const input = { ...saved, draft: "Result card: timeline" };
  primeChatDraft(project, saved);
  rememberChat(project, input);
  const request = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  assert.equal(markDraftSubmitted(project, input), true);
  assert.equal(chatDraftDirty(project), false);
  rememberChat(project, { ...input });
  await flushChatDraft(project);
  assert.equal(request.mock.callCount(), 0);
  assert.equal(readChatDraftBackup(project, saved.conversationId), undefined);
  const newer = { ...input, draft: "typed after retry" };
  rememberChat(project, newer);
  assert.equal(markDraftSubmitted(project, input), false);
  assert.ok(chatDraftDirty(project));
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "typed after retry");
  await flushChatDraft(project);
  assert.equal(request.mock.callCount(), 1);
});

test("an independent server change survives recovery and a concurrent text edit requires a choice", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("original");
  primeChatDraft(project, saved);
  const local: Conversation = { ...saved, draft: "local", draftContent: [{ type: "text", text: "local" }] };
  rememberChat(project, local);
  const remote = { ...saved, modelSelections: { image: "newer" } };
  const restored = primeChatDraft(project, remote);
  assert.equal(restored.draft, "local");
  assert.deepEqual(restored.modelSelections, remote.modelSelections);
  assert.equal(chatDraftConflict(project), false);
  const changed = { ...remote, draft: "another window" };
  assert.deepEqual(primeChatDraft(project, changed), changed);
  assert.ok(chatDraftConflict(project));
  const request = t.mock.method(globalThis, "fetch", async () => Response.json({}));
  await assert.rejects(flushChatDraft(project), { code: "revision_conflict" });
  assert.equal(request.mock.callCount(), 0);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "local");
  const choice = resolveChatDraft(project, true)!;
  assert.equal(choice.draft, "local");
  assert.deepEqual(choice.modelSelections, changed.modelSelections);
  await flushChatDraft(project);
  assert.equal(readChatDraftBackup(project, saved.conversationId), undefined);
  assert.equal(request.mock.callCount(), 1);
  rememberChat(project, { ...choice, draft: "pending" });
  primeChatDraft(project, changed);
  assert.equal(resolveChatDraft(project, false)?.draft, changed.draft);
  assert.equal(readChatDraftBackup(project, saved.conversationId), undefined);
});

test("a late receipt cannot clear another tab's generation even with matching text", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "same text" });
  const key = [...items.keys()].find(k => k.includes(project))!;
  t.mock.method(globalThis, "fetch", async () => {
    storage.setItem(key, JSON.stringify({ ...JSON.parse(items.get(key)!), generation: crypto.randomUUID() }));
    return Response.json({});
  });
  await flushChatDraft(project);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "same text");
});

test("a quota error retains the unsaved text in memory and a successful retry clears the warning", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  primeChatDraft(project, saved);
  t.mock.method(storage, "setItem", () => { throw new Error("quota"); });
  let failed = true;
  t.mock.method(globalThis, "fetch", async () => failed
    ? Response.json({ code: "session_expired" }, { status: 409 })
    : Response.json({}));
  rememberChat(project, { ...saved, draft: "limited space" });
  await assert.rejects(flushChatDraft(project), { code: "session_expired" });
  assert.equal(chatDraftMemoryOnly(project), true);
  assert.equal(primeChatDraft(project, saved).draft, "limited space");
  assert.equal(primeChatDraft(project, conversation("another thread")).draft, "another thread");
  assert.equal(primeChatDraft(project, saved).draft, "limited space");
  failed = false;
  await flushChatDraft(project);
  assert.equal(chatDraftMemoryOnly(project), false);
  assert.equal(chatDraftDirty(project), false);
});

test("a failed replacement keeps the older assistant backup pending through reload until a decision", async t => {
  const module = "../../../apps/web/src/backend/chatDrafts.ts";
  const writes: string[] = [];
  t.mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    writes.push(JSON.parse(String(init.body)).draft);
    return Response.json({});
  });
  let capacity = Infinity;
  t.mock.method(storage, "setItem", (key: string, value: string) => {
    if (value.length > capacity) throw new Error("quota");
    items.set(key, value);
  });
  for (const restore of [false, true]) {
    const project = crypto.randomUUID();
    const saved = conversation("saved line");
    primeChatDraft(project, saved);
    rememberChat(project, { ...saved, draft: "older line" });
    const key = [...items.keys()].find(k => k.includes(project))!;
    capacity = items.get(key)!.length;
    rememberChat(project, { ...saved, draft: "newer line that exceeds the quota" });
    assert.equal(chatDraftMemoryOnly(project), true);
    assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "newer line that exceeds the quota");
    capacity = Infinity;
    const reload = await import(`${module}?quota=${project}`);
    assert.equal(reload.primeChatDraft(project, saved).draft, saved.draft);
    assert.ok(reload.chatDraftConflict(project));
    await assert.rejects(reload.flushChatDraft(project), { code: "revision_conflict" });
    assert.deepEqual(writes, []);
    assert.equal(reload.resolveChatDraft(project, restore)?.draft, restore ? "older line" : saved.draft);
    if (restore) await reload.flushChatDraft(project);
    assert.deepEqual(writes, restore ? ["older line"] : []);
    assert.equal(items.has(key), false);
  }
});

test("queued writes from a previous activation do not replay after a conflict on reacquire", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("original");
  const sent = deferred();
  const release = deferred();
  const request = t.mock.method(globalThis, "fetch", async () => {
    sent.resolve();
    await release.promise;
    return Response.json({});
  });
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "sending" });
  const first = flushChatDraft(project);
  await sent.promise;
  rememberChat(project, { ...saved, draft: "newer" });
  const queued = flushChatDraft(project);
  primeChatDraft(project, { ...saved, draft: "different owner" });
  assert.ok(chatDraftConflict(project));
  release.resolve();
  await Promise.all([first, queued]);
  assert.equal(request.mock.callCount(), 1);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "newer");
});

test("a stale choice cannot clear or replace another tab's newer recovery", () => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "earlier local" });
  primeChatDraft(project, { ...saved, draft: "server changed" });
  const key = [...items.keys()].find(k => k.includes(project))!;
  const record = JSON.parse(items.get(key)!);
  storage.setItem(key, JSON.stringify({
    ...record, generation: crypto.randomUUID(), draft: { ...record.draft, draft: "other tab" },
  }));
  assert.equal(resolveChatDraft(project, false), undefined);
  assert.equal(resolveChatDraft(project, true), undefined);
  assert.ok(chatDraftConflict(project));
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "other tab");
});

test("saving a newer memory-only draft does not resurrect the previous durable draft", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "old local" });
  t.mock.method(storage, "setItem", () => { throw new Error("quota"); });
  t.mock.method(globalThis, "fetch", async () => Response.json({}));
  const latest = { ...saved, draft: "newer local" };
  rememberChat(project, latest);
  await flushChatDraft(project);
  assert.equal(readChatDraftBackup(project, saved.conversationId), undefined);
  assert.equal(primeChatDraft(project, latest).draft, latest.draft);
  assert.equal(chatDraftConflict(project), false);
});

test("a storage-busy reply cannot retry an old draft into the next editing session", async (t) => {
  const { installEditingState } = await import("../../../apps/web/src/backend/editSession.ts");
  const { rotateSession } = await import("../../../apps/web/src/backend/api.ts");
  const project = crypto.randomUUID();
  installEditingState(project, { mode: "edit" });
  const saved = conversation("server");
  const sent = deferred();
  const request = t.mock.method(globalThis, "fetch", async () => {
    sent.resolve();
    return Response.json({ code: "storage_busy" }, { status: 409 });
  });
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "old owner" });
  const pending = flushChatDraft(project);
  await sent.promise;
  installEditingState(project, { mode: "preview" });
  await rotateSession();
  installEditingState(project, { mode: "edit" });
  await pending;
  primeChatDraft(project, { ...saved, draft: "new owner" });
  assert.equal(request.mock.callCount(), 1);
  assert.equal(readChatDraftBackup(project, saved.conversationId)?.draft, "old owner");
  assert.ok(chatDraftConflict(project));
});

test("undo during a delayed receipt stays recoverable without replacing unrelated server edits", async (t) => {
  const sent = deferred();
  const release = deferred();
  t.mock.method(globalThis, "fetch", async () => {
    sent.resolve();
    await release.promise;
    return Response.json({});
  });
  const project = crypto.randomUUID();
  const original = conversation("");
  const intermediate = { ...original, draft: "temporary" };
  primeChatDraft(project, original);
  rememberChat(project, intermediate);
  const saving = flushChatDraft(project);
  await sent.promise;
  rememberChat(project, original);
  const remote = { ...intermediate, modelSelections: { image: "remote" } };
  assert.deepEqual(primeChatDraft(project, remote), remote);
  assert.ok(chatDraftConflict(project));
  release.resolve();
  await saving;
  const recovered = resolveChatDraft(project, true)!;
  assert.equal(recovered.draft, "");
  assert.deepEqual(recovered.modelSelections, remote.modelSelections);
  assert.equal(readChatDraftBackup(project, original.conversationId)?.draft, "");
  await flushChatDraft(project);
  assert.equal(readChatDraftBackup(project, original.conversationId), undefined);
});

test("a queued undo preserves pending fields and leaves unchanged server fields alone", async (t) => {
  const sent = deferred();
  const release = deferred();
  t.mock.method(globalThis, "fetch", async () => {
    sent.resolve();
    await release.promise;
    return Response.json({});
  });
  const project = crypto.randomUUID();
  const saved = conversation("original");
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "sent" });
  const sending = flushChatDraft(project);
  await sent.promise;
  rememberChat(project, saved);
  const queued = flushChatDraft(project);
  rememberChat(project, { ...saved, modelSelections: { image: "local" } });
  const remote = { ...saved, draft: "other window" };
  primeChatDraft(project, remote);
  assert.ok(chatDraftConflict(project));
  release.resolve();
  await Promise.all([sending, queued]);
  const local = resolveChatDraft(project, true)!;
  assert.equal(local.draft, saved.draft);
  assert.deepEqual(local.modelSelections, { image: "local" });
});

function tabSession(seed?: Map<string, string>) {
  const records = new Map(seed);
  return {
    getItem: (key: string) => records.get(key) ?? null,
    setItem: (key: string, value: string) => records.set(key, String(value)),
    removeItem: (key: string) => records.delete(key),
    snapshot: () => new Map(records),
  };
}

function restoreSessionStorage(previous: PropertyDescriptor | undefined) {
  if (previous) Object.defineProperty(globalThis, "sessionStorage", previous);
  else Reflect.deleteProperty(globalThis, "sessionStorage");
}

test("first-edit copies keep only the latest text per project and field without touching chat drafts", async (t) => {
  const { readFirstEditText, saveFirstEditText } = await import("../../../apps/web/src/backend/firstEditDrafts.ts");
  const previous = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  t.after(() => restoreSessionStorage(previous));
  const session = tabSession();
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: session });
  const project = crypto.randomUUID();
  const saved = conversation("original");
  primeChatDraft(project, saved);
  assert.ok(saveFirstEditText(project, "Chat", "first"));
  assert.ok(saveFirstEditText(project, "Chat", "first line"));
  assert.ok(saveFirstEditText(project, "Prompt", "pan left"));
  assert.equal(session.snapshot().size, 2);
  assert.equal(readFirstEditText(project, "Chat"), "first line");
  assert.equal(readFirstEditText(crypto.randomUUID(), "Chat"), "");
  assert.ok(saveFirstEditText(project, "Chat", ""));
  assert.equal(readFirstEditText(project, "Chat"), "");
  assert.equal(readFirstEditText(project, "Prompt"), "pan left");
  assert.equal(chatDraftDirty(project), false);
  assert.equal(readChatDraftBackup(project, saved.conversationId), undefined);
  session.setItem = () => { throw new Error("quota"); };
  assert.equal(saveFirstEditText(project, "Prompt", "pan right"), false);
  assert.equal(readFirstEditText(project, "Prompt"), "pan left");
});

test("each tab keeps its own chat recovery record for the same conversation", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  const conversationId = saved.conversationId!;
  const sessionA = tabSession();
  const sessionB = tabSession();
  const previousSession = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const module = "../../../apps/web/src/backend/chatDrafts.ts";
  const sentB = deferred();
  const releaseB = deferred();
  t.mock.method(globalThis, "fetch", async (...args: Parameters<typeof fetch>) => {
    const init = args[1];
    assert.equal(JSON.parse(String(init?.body)).draft, "C");
    sentB.resolve();
    await releaseB.promise;
    return Response.json({});
  });
  let flushB: Promise<void> | undefined;
  try {
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionA });
    const a = await import(`${module}?writer=a-${project}`);
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionB });
    const b = await import(`${module}?writer=b-${project}`);
    const writerA = sessionA.getItem("opendirector.chatDraftWriter.v1");
    const writerB = sessionB.getItem("opendirector.chatDraftWriter.v1");
    assert.ok(writerA);
    assert.ok(writerB);
    assert.notEqual(writerA, writerB);
    a.primeChatDraft(project, saved);
    b.primeChatDraft(project, saved);
    b.rememberChat(project, { ...saved, draft: "C" });
    flushB = b.flushChatDraft(project);
    await sentB.promise;
    a.rememberChat(project, { ...saved, draft: "D" });
    assert.equal([...items.keys()].filter(key => key.includes(project) && key.includes(conversationId)).length, 2);
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionB });
    const bReloaded = await import(`${module}?writer=b-reload-${project}`);
    assert.equal(bReloaded.primeChatDraft(project, saved).draft, "C");
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionA });
    const aReloaded = await import(`${module}?writer=a-reload-${project}`);
    assert.equal(aReloaded.primeChatDraft(project, saved).draft, "D");
    releaseB.resolve();
    await flushB;
    assert.equal(aReloaded.readChatDraftBackup(project, saved.conversationId)?.draft, "D");

    Object.defineProperty(globalThis, "sessionStorage", {
      configurable: true,
      get() { throw new Error("denied"); },
    });
    const fallbackProject = crypto.randomUUID();
    const fallbackSaved = conversation("fallback server");
    const fallbackConversationId = fallbackSaved.conversationId!;
    const fallback = await import(`${module}?fallback=first-${fallbackProject}`);
    fallback.primeChatDraft(fallbackProject, fallbackSaved);
    fallback.rememberChat(fallbackProject, { ...fallbackSaved, draft: "fallback draft" });
    const fallbackKeys = [...items.keys()].filter(key => key.includes(fallbackProject) && key.includes(fallbackConversationId));
    assert.equal(fallbackKeys.length, 1);
    assert.equal(fallbackKeys[0]!.split(":").length, 4);
    const fallbackReload = await import(`${module}?fallback=reload-${fallbackProject}`);
    assert.equal(fallbackReload.primeChatDraft(fallbackProject, fallbackSaved).draft, "fallback draft");
  } finally {
    releaseB.resolve();
    await flushB?.catch(() => {});
    restoreSessionStorage(previousSession);
  }
});

test("an opener-created tab with copied session storage keeps its own chat recovery record", async (t) => {
  const project = crypto.randomUUID();
  const saved = conversation("server");
  const conversationId = saved.conversationId!;
  const module = "../../../apps/web/src/backend/chatDrafts.ts";
  const previousSession = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const windowA = { name: "opener-tab" };
  const windowB = { name: "" };
  const sessionA = tabSession();
  const sentB = deferred();
  const releaseB = deferred();
  t.mock.method(globalThis, "fetch", async (...args: Parameters<typeof fetch>) => {
    const init = args[1];
    assert.equal(JSON.parse(String(init?.body)).draft, "C");
    sentB.resolve();
    await releaseB.promise;
    return Response.json({});
  });
  let flushB: Promise<void> | undefined;
  try {
    Object.defineProperty(globalThis, "window", { configurable: true, value: windowA });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionA });
    const a = await import(`${module}?opener=a-${project}`);
    const writerA = sessionA.getItem("opendirector.chatDraftWriter.v1");
    assert.ok(writerA);
    assert.equal(writerA, "opener-tab");
    assert.equal(windowA.name, "opener-tab");
    const copied = sessionA.snapshot();
    assert.equal(copied.get("opendirector.chatDraftWriter.v1"), writerA);
    const sessionB = tabSession(copied);
    Object.defineProperty(globalThis, "window", { configurable: true, value: windowB });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionB });
    const b = await import(`${module}?opener=b-${project}`);
    const writerB = sessionB.getItem("opendirector.chatDraftWriter.v1");
    assert.ok(writerB);
    assert.notEqual(writerB, writerA);
    assert.equal(windowB.name, writerB);
    a.primeChatDraft(project, saved);
    b.primeChatDraft(project, saved);
    b.rememberChat(project, { ...saved, draft: "C" });
    flushB = b.flushChatDraft(project);
    await sentB.promise;
    a.rememberChat(project, { ...saved, draft: "D" });
    assert.equal([...items.keys()].filter(key => key.includes(project) && key.includes(conversationId)).length, 2);
    Object.defineProperty(globalThis, "window", { configurable: true, value: windowA });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionA });
    const aReloaded = await import(`${module}?opener=a-reload-${project}`);
    assert.equal(sessionA.getItem("opendirector.chatDraftWriter.v1"), writerA);
    assert.equal(aReloaded.primeChatDraft(project, saved).draft, "D");
    Object.defineProperty(globalThis, "window", { configurable: true, value: windowB });
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: sessionB });
    const bReloaded = await import(`${module}?opener=b-reload-${project}`);
    assert.equal(sessionB.getItem("opendirector.chatDraftWriter.v1"), writerB);
    assert.equal(bReloaded.primeChatDraft(project, saved).draft, "C");
    releaseB.resolve();
    await flushB;
  } finally {
    releaseB.resolve();
    await flushB?.catch(() => {});
    restoreSessionStorage(previousSession);
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});
