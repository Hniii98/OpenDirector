import assert from "node:assert/strict";
import test from "node:test";
import type { ProjectSnapshot } from "../../../apps/web/src/contracts/generated.ts";
import type { CanvasDocument, GenerationSettings } from "../../../apps/web/src/features/providers/model.ts";

class MemoryStorage {
  private records = new Map<string, string>();
  get length() { return this.records.size; }
  clear() { this.records.clear(); }
  getItem(key: string) { return this.records.get(key) ?? null; }
  key(index: number) { return [...this.records.keys()][index] ?? null; }
  removeItem(key: string) { this.records.delete(key); }
  setItem(key: string, value: string) { this.records.set(key, String(value)); }
}

const storage = new MemoryStorage();
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });
Object.defineProperty(globalThis, "sessionStorage", {
  configurable: true,
  value: new MemoryStorage(),
});
Object.defineProperty(globalThis, "window", {
  configurable: true,
  value: { addEventListener() {}, removeEventListener() {} },
});

const { clientPartitionId } = await import("../../../apps/web/src/backend/api.ts");
const {
  chatDraftDirty,
  flushChatDraft,
  primeChatDraft,
  readChatDraftBackup,
  rememberChat,
} = await import("../../../apps/web/src/backend/chatDrafts.ts");
const {
  clearCanvasDraft,
  hasCanvasDraft,
  readCanvasDraft,
  writeCanvasDraft,
} = await import("../../../apps/web/src/backend/workspaceDrafts.ts");
const { CreationClient } = await import("../../../apps/web/src/backend/creationClient.ts");
const { CreationProjection } = await import("../../../apps/web/src/backend/creationProjection.ts");
const projectFixture = (await import("../../fixtures/creation-project.json", { with: { type: "json" } })).default;
const { installEditingState } = await import("../../../apps/web/src/backend/editSession.ts");
const { workspaceProjection } = await import("../../../apps/web/src/backend/workspace.ts");
const { checkConflictChoices, setPendingRebase } = await import("../../../apps/web/src/features/canvas/workspace/canvasConflictStore.ts");
const { prepareWorkspaceHandoff } = await import("../../../apps/web/src/features/canvas/workspace/editHandoff.ts");
const { translate } = await import("../../../apps/web/src/i18n/messages.ts");

const conversation = (projectId: string, extra: Record<string, unknown> = {}) => ({
  conversationId: crypto.randomUUID(),
  draft: "saved server draft",
  draftContent: null,
  assets: [],
  thinking: "auto" as const,
  builtinModelThinking: {},
  modelSelections: {},
  runtime: "default" as const,
  runtimeModel: null,
  harnessModels: {},
  skills: [],
  messages: [],
  ...extra,
}) as any;

const document = (id: string, title = "Draft canvas") => ({
  id,
  title,
  nodes: [],
  edges: [],
  viewport: { x: 0, y: 0, zoom: 1 },
}) as any;

test("chat draft backups restore after a failed save and stay scoped to the browser partition", async () => {
  const projectId = crypto.randomUUID();
  const server = conversation(projectId);
  primeChatDraft(projectId, server);
  assert.equal(chatDraftDirty(projectId), false);
  const local = { ...server, draft: "unsaved second sentence" };
  rememberChat(projectId, local);
  assert.equal(chatDraftDirty(projectId), true);
  assert.equal(readChatDraftBackup(projectId, server.conversationId)?.draft, "unsaved second sentence");
  const backupKey = [...Array(storage.length).keys()]
    .map((index) => storage.key(index)!)
    .find((key) => key.includes(clientPartitionId) && key.includes(projectId) && key.includes(server.conversationId));
  assert.ok(backupKey);

  const original = globalThis.fetch;
  try {
    globalThis.fetch = (async () => Response.json(
      { detail: "conversation changed", code: "revision_conflict" }, { status: 409 },
    )) as typeof fetch;
    await assert.rejects(flushChatDraft(projectId), { code: "revision_conflict" });
    assert.equal(readChatDraftBackup(projectId, server.conversationId)?.draft, "unsaved second sentence");

    const restored = primeChatDraft(projectId, server);
    assert.equal(restored.draft, "unsaved second sentence");

    globalThis.fetch = (async (url: string, options?: RequestInit) => {
      assert.ok(String(url).endsWith("/assistant/draft"));
      assert.equal(options?.method, "PUT");
      return Response.json({});
    }) as typeof fetch;
    rememberChat(projectId, restored);
    await flushChatDraft(projectId);
    assert.equal(readChatDraftBackup(projectId, server.conversationId), undefined);
    assert.equal(chatDraftDirty(projectId), false);

    rememberChat(projectId, { ...local, draft: "other local edit" });
    const stored = JSON.parse(storage.getItem(backupKey!)!);
    stored.clientId = "another-browser-partition";
    storage.setItem(backupKey!, JSON.stringify(stored));
    assert.equal(readChatDraftBackup(projectId, server.conversationId), undefined);
    storage.removeItem(backupKey!);
  } finally {
    globalThis.fetch = original;
  }
});

const { assetSource } = await import("../../../apps/web/src/backend/assetSource.ts");
const { pasteFragment } = await import("../../../apps/web/src/features/canvas/operations.ts");
const { SaveQueue } = await import("../../../apps/web/src/features/canvas/saveQueue.ts");
const { applyCommand, createNode } = await import("../../../apps/web/src/features/providers/model.ts");
const { rebaseCanvasDocument, resolveNodeConflicts } = await import("../../../apps/web/src/backend/canvasRebase.ts");

test("a local text edit with the server's result accepts materialized text metadata", () => {
  const id = crypto.randomUUID();
  const baseNode = createNode("text", undefined, { title: "Notes", text: "old body" });
  const base = { ...document(id), nodes: [baseNode] };
  const localNode = {
    ...baseNode,
    data: { ...baseNode.data, title: "Local title", text: "new body" },
  };
  const remoteNode = {
    ...baseNode,
    data: {
      ...baseNode.data, text: "new body", assetState: "ready",
      backendAssetId: crypto.randomUUID(), mimeType: "text/markdown", byteSize: 10,
      mediaRole: "asset", generationProvenance: { source: "manual" }, media: {},
    },
  };
  const remote = { ...base, nodes: [remoteNode] };
  try {
    assert.equal(writeCanvasDraft(id, { ...base, nodes: [localNode] }, base), true);
    const recovered = readCanvasDraft(remote)!;
    assert.deepEqual(recovered.conflicts, []);
    const merged = recovered.merged.nodes[0];
    assert.equal(merged.data.title, "Local title");
    assert.equal(merged.data.text, "new body");
    assert.equal(merged.data.backendAssetId, remoteNode.data.backendAssetId);
    assert.equal(merged.data.byteSize, 10);
    assert.equal(writeCanvasDraft(id, {
      ...base,
      nodes: [{ ...localNode, data: { ...localNode.data, text: "other local body" } }],
    }, base), true);
    assert.equal(readCanvasDraft(remote)!.conflicts.length, 1);
  } finally {
    clearCanvasDraft(id);
  }
});

test("canvas draft hydration failure rejects open without clearing the saved draft", async () => {
  const originalFetch = globalThis.fetch;
  const snapshot = structuredClone(projectFixture) as any;
  const projectId = snapshot.project.id;
  const text = snapshot.assets.find((asset: any) => asset.kind === "text");
  assert.ok(text);
  const node = createNode("text", undefined, { title: "Notes", text: "base body" });
  const base = { ...document(projectId), nodes: [node] };
  const local = {
    ...base,
    nodes: [{ ...node, data: { ...node.data, text: "local body" } }],
  };
  assert.equal(writeCanvasDraft(projectId, local, base), true);
  assert.equal(hasCanvasDraft(projectId), true);
  const key = [...Array(sessionStorage.length).keys()]
    .map((index) => sessionStorage.key(index)!)
    .find((candidate) => candidate.includes(projectId) && candidate.includes("canvasDraft"))!;
  const rawBefore = sessionStorage.getItem(key);
  assert.ok(rawBefore?.includes("local body"));
  let fail = true;
  globalThis.fetch = async (url) => {
    const path = String(url);
    if (path.endsWith("/open-canvas"))
      return Response.json({ snapshot, edges: [], textsDeferred: true, view: null });
    if (path.includes("/canvas-texts")) {
      if (fail) return Response.json({ detail: "canvas texts unavailable" }, { status: 503 });
      return Response.json({ cursor: snapshot.eventCursor, texts: { [text.id]: "server body" } });
    }
    if (path.includes("/subscribe")) return new Response(new ReadableStream({ start() {} }));
    throw new Error(`Unexpected request ${path}`);
  };
  const client = new CreationClient(projectId);
  const projection = new CreationProjection(client);
  try {
    await assert.rejects(projection.open(), /canvas texts unavailable/);
    assert.equal(sessionStorage.getItem(key), rawBefore);
    assert.equal(hasCanvasDraft(projectId), true);
    fail = false;
    const retried = await projection.open();
    assert.equal(retried.nodes.find((item) => item.data.backendAssetId === text.id)?.data.assetState, "ready");
    assert.equal(sessionStorage.getItem(key), rawBefore);
  } finally {
    client.close();
    globalThis.fetch = originalFetch;
    clearCanvasDraft(projectId);
  }
});

test("canvas recovery keeps only the edited objects and rebases against newer server fields", () => {
  const projectId = crypto.randomUUID();
  const target = createNode("text", undefined, { title: "Original title" });
  const untouched = createNode("text", undefined, { text: "Large untouched payload".repeat(3000) });
  const base = { ...document(projectId), nodes: [target, untouched] };
  const renamed = { ...target, data: { ...target.data, title: "My unsaved title" } };
  const edited = { ...base, nodes: [renamed, untouched] };
  assert.equal(writeCanvasDraft(projectId, edited, base), true);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(candidate => candidate.includes(projectId))!;
  assert.ok(key.includes(clientPartitionId));
  const raw = sessionStorage.getItem(key)!;
  assert.ok(!raw.includes("Large untouched payload"));
  const remote = {
    ...base, title: "New project name",
    nodes: [{ ...target, position: { x: 100, y: 200 } }, createNode("image")],
  };
  const recovered = readCanvasDraft(remote)!;
  assert.deepEqual(recovered.conflicts, []);
  assert.equal(recovered.merged.title, remote.title);
  assert.equal(recovered.merged.nodes[0].data.title, renamed.data.title);
  assert.deepEqual(recovered.merged.nodes[0].position, remote.nodes[0].position);
  assert.equal(recovered.merged.nodes[1].id, remote.nodes[1].id);
  assert.equal(readCanvasDraft({ ...remote, id: crypto.randomUUID() }), undefined);
  const stored = JSON.parse(raw);
  stored.clientId = "another-browser-partition";
  sessionStorage.setItem(key, JSON.stringify(stored));
  assert.equal(readCanvasDraft(remote), undefined);
  clearCanvasDraft(projectId);
  assert.equal(sessionStorage.getItem(key), null);
});

test("a saved service model and frame edit reconciles with the projected canvas without a conflict", () => {
  const id = crypto.randomUUID();
  const first = createNode("image", undefined, { title: "first.png" });
  const last = createNode("image", undefined, { title: "last.png" });
  const configId = crypto.randomUUID();
  const baseNode = createNode("video", { x: 400, y: 50 }, {
    title: "Video",
    prompt: "Animate between these frames",
    settings: {
      mode: "video", model: "本地交互演示", aspectRatio: "auto", durationSeconds: 5,
      resolution: "2K", prompt: "Animate between these frames", modelConfigId: configId,
      count: 1, videoMode: "first-last", audioEnabled: true, frameSlotsInitialized: true,
      firstFrameNodeId: first.id, lastFrameNodeId: last.id,
    },
  });
  const withSettings = (settings: GenerationSettings) => ({
    ...baseNode,
    data: { ...baseNode.data, settings },
  });
  const localNode = withSettings({
    mode: "video", model: "MiniMax-H3", aspectRatio: "auto", durationSeconds: 5,
    resolution: "768P", prompt: "Animate between these frames", modelConfigId: configId,
    count: 1, videoMode: "first-last", audioEnabled: true, frameSlotsInitialized: true,
    audioCreationType: "audio", audioMode: "unified", imagePreset: "none",
    firstFrameNodeId: first.id,
  });
  const remoteNode = withSettings({
    mode: "video", model: "本地交互演示", aspectRatio: "auto", durationSeconds: 5,
    resolution: "768P", prompt: "Animate between these frames", modelConfigId: configId,
    count: 1, videoMode: "first-last", audioEnabled: true, frameSlotsInitialized: true,
    firstFrameNodeId: first.id,
  });
  const edges = [
    { id: "first-edge", source: first.id, target: baseNode.id, intent: "generation_input" },
    { id: "last-edge", source: last.id, target: baseNode.id, intent: "generation_input" },
  ] as CanvasDocument["edges"];
  const base = { ...document(id), nodes: [first, last, baseNode], edges };
  const local = { ...base, nodes: [first, last, localNode] };
  const remote = { ...base, nodes: [first, last, remoteNode] };
  try {
    assert.equal(writeCanvasDraft(id, local, base), true);
    assert.equal(readCanvasDraft(remote), undefined);
    assert.equal(hasCanvasDraft(id), false);

    assert.equal(writeCanvasDraft(id, local, base), true);
    const changedModel = withSettings({
      ...remoteNode.data.settings,
      modelConfigId: crypto.randomUUID(),
    });
    const conflict = readCanvasDraft({ ...remote, nodes: [first, last, changedModel] })!;
    assert.equal(conflict.conflicts.length, 1);
    assert.deepEqual(conflict.conflicts[0]!.groups, ["model_parameters"]);
    assert.equal(
      conflict.merged.nodes.find((node) => node.id === baseNode.id)?.data.settings?.modelConfigId,
      changedModel.data.settings?.modelConfigId,
    );
  } finally {
    clearCanvasDraft(id);
  }
});

test("a newly created image draft reconciles with its server projection without a conflict", () => {
  const id = crypto.randomUUID();
  const configId = crypto.randomUUID();
  const node = createNode("image", { x: 330, y: 170 }, {
    title: "Image 1",
    settings: {
      mode: "image", model: "Codex · Image generation", aspectRatio: "1:1",
      durationSeconds: 5, resolution: "auto", prompt: "", count: 1,
      audioEnabled: true, videoMode: "reference", audioCreationType: "audio",
      audioMode: "unified", imagePreset: "none", modelConfigId: configId,
    },
  });
  const base = document(id);
  const local = { ...base, nodes: [node] };
  const remoteNode = {
    ...node,
    zIndex: 0,
    data: {
      ...node.data,
      promptContent: [],
      promptMentions: [],
      settings: {
        mode: "image", model: "本地交互演示", aspectRatio: "1:1",
        durationSeconds: 5, resolution: "auto", prompt: "", modelConfigId: configId,
        count: 1, imagePreset: "none", faceEmphasis: false, imageQuality: "auto",
      },
    },
  };
  const remote = { ...base, nodes: [remoteNode] };
  try {
    assert.equal(writeCanvasDraft(id, local, base), true);
    assert.equal(readCanvasDraft(remote), undefined);
    assert.equal(hasCanvasDraft(id), false);

    assert.equal(writeCanvasDraft(id, local, base), true);
    const changed = { ...remoteNode, data: { ...remoteNode.data, title: "Other" } };
    const conflict = readCanvasDraft({ ...remote, nodes: [changed] })!;
    assert.equal(conflict.conflicts.length, 1);
    assert.equal(conflict.merged.nodes[0]!.data.title, "Other");
  } finally {
    clearCanvasDraft(id);
  }
});

test("a recovered canvas conflict keeps the server value pending explicit resolution", () => {
  const projectId = crypto.randomUUID();
  const node = createNode("text");
  const withTitle = (title: string, x = 0) => ({
    ...document(projectId),
    nodes: [{ ...node, position: { x, y: 0 }, data: { ...node.data, title } }],
  });
  const base = withTitle("Original");
  const latest = withTitle("Local");
  assert.equal(writeCanvasDraft(projectId, latest, base), true);
  const remote = withTitle("Agent edit", 25);
  const recovered = readCanvasDraft(remote)!;
  assert.equal(recovered.merged.nodes[0].data.title, "Agent edit");
  assert.equal(recovered.conflicts.length, 1);
  assert.equal(recovered.conflicts[0].localNode?.data.title, "Local");
  const chosen = resolveNodeConflicts(recovered, { [node.id]: "keepMine" });
  assert.equal(chosen.nodes[0].data.title, "Local");
  assert.equal(chosen.nodes[0].position.x, 25);
  assert.equal(readCanvasDraft(remote)?.conflicts.length, 1);
  assert.equal(readCanvasDraft(chosen), undefined);
  assert.equal(readCanvasDraft(base), undefined);
});

async function revealHiddenImage(t: test.TestContext) {
  const fixture = structuredClone(projectFixture) as ProjectSnapshot;
  const image = fixture.canvasItems.find(item => item.kind === "image")!;
  const snapshot = { ...fixture, canvasItems: [{ ...image, visible: false, title: "Original" }] };
  const client = new CreationClient(snapshot.project.id);
  t.after(() => {
    client.close();
    clearCanvasDraft(client.id);
  });
  client.view = async () => ({
    projectId: client.id, clientId: "fixture", viewport: { x: 0, y: 0, zoom: 1 },
    selectedItemIds: [], activeEditorId: null, playheads: [], generationCounts: {},
  });
  client.install(snapshot);
  const projection = new CreationProjection(client);
  const base = await projection.read();
  const shown = applyCommand(base, { type: "add-nodes", nodes: [base.hiddenNodes![0]] });
  const updated = { ...snapshot.canvasItems[0], revision: 4, title: "Server edit", locked: true };
  client.install({ ...snapshot, canvasItems: [updated], eventCursor: snapshot.eventCursor + 1 });
  projection.basis = client.snapshot;
  const remote = await projection.read();
  projection.baseline = remote;
  async function checkShowOnly(merged: CanvasDocument) {
    assert.equal(merged.nodes[0].data.title, updated.title);
    assert.equal(merged.nodes[0].locked, true);
    assert.deepEqual(await projection.prepare(merged), {
      operations: [{ type: "canvas.show", payload: { item: { ...updated, visible: true } } }],
      versions: [{ objectType: "canvas_item", id: image.id, revision: 4 }],
    });
  }
  return { base, shown, remote, id: image.id, checkShowOnly };
}

test("recovering a hidden image keeps the newer server title and lock when showing it", async t => {
  const { base, shown, remote, checkShowOnly } = await revealHiddenImage(t);
  assert.ok(writeCanvasDraft(base.id, shown, base));
  const recovered = readCanvasDraft(remote)!;
  assert.deepEqual(recovered.conflicts, []);
  await checkShowOnly(recovered.merged);
});

test("recovering a hidden image renamed by both editors requires a choice", async t => {
  const { base, shown, remote, id, checkShowOnly } = await revealHiddenImage(t);
  const renamed = applyCommand(shown, { type: "update-node", id, patch: { data: { title: "Local edit" } } });
  assert.ok(writeCanvasDraft(base.id, renamed, base));
  const rebased = readCanvasDraft(remote)!;
  assert.deepEqual(rebased.conflicts.map(c => c.nodeId), [id]);
  assert.equal(rebased.conflicts[0].localNode?.data.title, "Local edit");
  assert.equal(rebased.conflicts[0].remoteNode?.data.title, "Server edit");
  const result = await checkConflictChoices({ projectId: base.id, rebased }, { [id]: "takeTheirs" }, remote);
  assert.deepEqual(result.conflicts, []);
  await checkShowOnly(result.merged);
});

test("recovering a hidden image deleted on the server requires a choice before restoring it", async t => {
  const { base, shown, id } = await revealHiddenImage(t);
  assert.ok(writeCanvasDraft(base.id, shown, base));
  const recovered = readCanvasDraft({ ...base, hiddenNodes: [] })!;
  assert.deepEqual(recovered.conflicts.map(c => c.nodeId), [id]);
  assert.deepEqual(recovered.merged.nodes, []);
});

test("canvas recovery protects newer server links and retains a new hidden reference source", () => {
  const projectId = crypto.randomUUID();
  const source = createNode("image");
  const target = createNode("video");
  const edge = { id: "ref", source: source.id, target: target.id };
  const base = { ...document(projectId), nodes: [source, target] };
  const removed = { ...base, nodes: [target] };
  assert.equal(writeCanvasDraft(projectId, removed, base), true);
  const conflict = readCanvasDraft({ ...base, edges: [edge] })!;
  assert.deepEqual(conflict.conflicts.map(entry => entry.nodeId), [source.id]);
  assert.deepEqual(conflict.merged.edges, [edge]);

  const local = { ...removed, hiddenNodes: [source], edges: [edge] };
  assert.equal(writeCanvasDraft(projectId, local, removed), true);
  const restored = readCanvasDraft(removed)!;
  assert.deepEqual(restored.conflicts, []);
  assert.equal(restored.merged.hiddenNodes?.[0].id, source.id);
  assert.deepEqual(restored.merged.edges, [edge]);
  clearCanvasDraft(projectId);
});

test("group draft recovery offers the original world positions in either direction without copying child media", () => {
  const id = crypto.randomUUID();
  const group = createNode("group");
  const nested = { ...createNode("group"), parentId: group.id, position: { x: 10, y: 0 } };
  const child = { ...createNode("text", undefined, { text: "Heavy payload".repeat(3000) }), parentId: nested.id };
  const at = (x: number, relative: number) => ({ ...document(id), nodes: [
    { ...group, position: { x, y: 0 } }, nested, { ...child, position: { x: relative, y: 0 } },
  ] });
  const base = at(90, 20), movedGroup = at(110, 20), movedChild = at(90, 25);
  for (const [local, remote, mine, theirs] of [
    [movedGroup, movedChild, 140, 125],
    [movedChild, movedGroup, 125, 140],
  ] as const) {
    assert.ok(writeCanvasDraft(id, local, base));
    if (local === movedGroup) {
      const key = Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)!).find(k => k.includes(id))!;
      assert.ok(!sessionStorage.getItem(key)!.includes("Heavy payload"));
    }
    const result = readCanvasDraft(remote)!;
    assert.deepEqual(result.conflicts.map(c => [c.nodeId, c.groups]), [[child.id, ["geometry_hierarchy"]]]);
    for (const [choice, expected] of [["keepMine", mine], ["takeTheirs", theirs]] as const) {
      const resolved = resolveNodeConflicts(result, { [child.id]: choice });
      assert.equal(resolved.nodes.reduce((sum, node) => sum + node.position.x, 0), expected);
    }
  }
  clearCanvasDraft(id);
});

test("invalid combined group trees retain the draft and allow explicit local or remote recovery", async () => {
  const id = crypto.randomUUID();
  const a = createNode("group"), b = createNode("group");
  const base = { ...document(id), nodes: [a, b] };
  const local = { ...base, nodes: [{ ...a, parentId: b.id }, b] };
  const parents = (doc: CanvasDocument) => doc.nodes.map(n => [n.id, n.parentId]);
  for (const remote of [{ ...base, nodes: [a] }, { ...base, nodes: [a, { ...b, parentId: a.id }] }]) {
    assert.ok(writeCanvasDraft(id, local, base));
    const result = readCanvasDraft(remote)!;
    assert.ok(result?.conflicts.length);
    assert.deepEqual(parents(result.merged), parents(remote));
    assert.ok(readCanvasDraft(remote)?.conflicts.length);
    const choices = { [a.id]: "keepMine", [b.id]: "keepMine" } as const;
    assert.deepEqual(parents(resolveNodeConflicts(result, choices)), parents(local));
    assert.deepEqual(parents(resolveNodeConflicts(result, {})), parents(remote));
    const checked = await checkConflictChoices({ projectId: id, rebased: result }, choices, remote);
    assert.deepEqual(checked.conflicts, []);
    assert.deepEqual(parents(checked.merged), parents(local));
    clearCanvasDraft(id);
  }
});

test("reloading a committed image paste before its response preserves real conflicts", () => {
  const id = crypto.randomUUID();
  const base = document(id);
  const assetId = crypto.randomUUID();
  const source = createNode("image", undefined, { backendAssetId: assetId, src: "blob:preview" });
  const { document: pasted } = pasteFragment(base, { nodes: [source], edges: [] });
  const copy = pasted.nodes[0];
  assert.equal(copy.data.copiedSourceId, source.id);
  const hydrated = structuredClone(copy);
  delete hydrated.data.copiedSourceId;
  hydrated.data.src = assetSource(id, assetId);
  assert.equal(writeCanvasDraft(id, pasted, base), true);
  for (const changed of [
    { ...hydrated, locked: true },
    { ...hydrated, position: { x: 999, y: 250 } },
    { ...hydrated, data: { ...hydrated.data, src: assetSource(crypto.randomUUID(), assetId) } },
    { ...hydrated, data: { ...hydrated.data, title: "Changed" } },
    { ...hydrated, data: { ...hydrated.data, backendAssetId: crypto.randomUUID() } },
  ]) {
    const recovered = readCanvasDraft({ ...base, nodes: [changed] })!;
    assert.equal(recovered.conflicts.length, 1);
    assert.equal(recovered.merged.nodes[0], changed);
  }
  assert.equal(readCanvasDraft({ ...base, nodes: [hydrated] }), undefined);
  const saved = { ...base, nodes: [hydrated] };
  const moved = { ...copy, position: { x: 32, y: 88 } };
  for (const nodes of [[], [moved]]) {
    assert.ok(writeCanvasDraft(id, { ...base, nodes }, base, pasted));
    const result = readCanvasDraft(saved)!;
    assert.deepEqual(result.conflicts, []);
    assert.deepEqual(result.merged.nodes.map(n => n.position), nodes.map(n => n.position));
    if (nodes.length) assert.equal(result.merged.nodes[0].data.src, hydrated.data.src);
    const edited = { ...hydrated, data: { ...hydrated.data, title: "Remote edit" } };
    assert.equal(readCanvasDraft({ ...base, nodes: [edited] })!.conflicts.length, 1);
  }
  clearCanvasDraft(id);
});

test("a recovered local link conflicts with remote deletion of its source", () => {
  const id = crypto.randomUUID();
  const source = createNode("image", undefined, { src: "blob:image", backendAssetId: crypto.randomUUID() });
  const target = createNode("video");
  const base = { ...document(id), nodes: [source, target] };
  const local = applyCommand(base, {
    type: "add-edge", edge: { id: "ref", source: source.id, target: target.id },
  });
  const remote = { ...base, nodes: [target] };
  assert.deepEqual(rebaseCanvasDocument(base, local, remote).conflicts.map(entry => entry.nodeId), [source.id]);
  assert.equal(writeCanvasDraft(id, local, base), true);
  const result = readCanvasDraft(remote)!;
  assert.deepEqual(result.conflicts.map(entry => entry.nodeId), [source.id]);
  assert.deepEqual(result.merged.edges, []);
  const restored = resolveNodeConflicts(result, { [source.id]: "keepMine" });
  assert.deepEqual(restored.edges, local.edges);
  assert.ok(restored.nodes.some(node => node.id === source.id));
  clearCanvasDraft(id);
});

test("handoff backs up an undo while a submitted canvas save awaits acknowledgement", async () => {
  const id = crypto.randomUUID();
  const node = createNode("text", undefined, { title: "Original" });
  const base = { ...document(id), nodes: [node] };
  const submitted = { ...base, nodes: [{ ...node, data: { ...node.data, title: "Submitted" } }] };
  installEditingState(id, { mode: "edit" });
  const projection = workspaceProjection(id);
  projection.baseline = base;
  assert.equal(writeCanvasDraft(id, submitted, base), true);
  let acknowledge!: () => void;
  let commit!: (snapshot: typeof submitted) => void;
  const receipt = new Promise<void>(resolve => { acknowledge = resolve; });
  const committed = new Promise<typeof submitted>(resolve => { commit = resolve; });
  const queue = new SaveQueue<{ snapshot: typeof base }>(async ({ snapshot }) => {
    commit(snapshot);
    await receipt;
    projection.baseline = snapshot;
    return true;
  });
  const persist = (snapshot: typeof base) => queue.enqueue({ snapshot });
  const saving = persist(submitted);
  const server = await committed;
  const runtime = runtimeFor(id, base, { saveQueue: { current: queue }, persist });
  const handoff = prepareWorkspaceHandoff(runtime);
  try {
    const restored = readCanvasDraft(server)!;
    assert.deepEqual(restored.conflicts, []);
    assert.equal(restored.merged.nodes[0].data.title, "Original");
    const remote = { ...base, nodes: [{ ...node, data: { ...node.data, title: "Later edit" } }] };
    const conflict = readCanvasDraft(remote)!;
    assert.equal(conflict.merged.nodes[0].data.title, "Later edit");
    assert.equal(conflict.conflicts[0].localNode?.data.title, "Original");
  } finally {
    acknowledge();
    await saving;
    await handoff;
  }
  assert.deepEqual(await handoff, { ok: true });
  assert.equal(queue.activeSave, undefined);
  assert.equal(readCanvasDraft(projection.baseline), undefined);
  assert.equal(readCanvasDraft(server), undefined);
});

test("partial undo retains pending fields and other objects whether the save committed or failed", () => {
  const id = crypto.randomUUID();
  const a = createNode("text", undefined, { title: "Original" });
  const b = createNode("image");
  const added = createNode("video");
  const base = { ...document(id), nodes: [a, b] };
  const moved = { ...a, position: { x: 100, y: 200 } };
  const submitted = { ...base, nodes: [{ ...moved, data: { ...moved.data, title: "Submitted" } }, added] };
  const local = { ...base, nodes: [moved, b] };
  assert.equal(writeCanvasDraft(id, local, base, submitted), true);
  for (const server of [base, submitted]) {
    const remote = { ...server, nodes: [{ ...server.nodes[0], color: "#cafeba" }, ...server.nodes.slice(1)] };
    const restored = readCanvasDraft(remote)!;
    assert.deepEqual(restored.conflicts, []);
    assert.deepEqual(restored.merged.nodes.map(node => node.id), [a.id, b.id]);
    assert.equal(restored.merged.nodes[0].data.title, "Original");
    assert.equal(restored.merged.nodes[0].color, "#cafeba");
    assert.deepEqual(restored.merged.nodes[0].position, moved.position);
  }
  clearCanvasDraft(id);
});

test("undo clears a canvas draft and a failed replacement keeps the older draft marked stale", () => {
  const projectId = crypto.randomUUID();
  const base = document(projectId);
  const older = createNode("text", undefined, { title: "Older backup" });
  const newer = createNode("image", undefined, { title: "Newer edits" });
  const edited = { ...base, nodes: [older] };
  assert.equal(writeCanvasDraft(projectId, edited, base), true);
  assert.equal(writeCanvasDraft(projectId, base, base), true);
  assert.equal(hasCanvasDraft(projectId), false);
  assert.equal(readCanvasDraft(base), undefined);

  assert.equal(writeCanvasDraft(projectId, edited, base), true);
  try {
    Object.defineProperty(sessionStorage, "setItem", {
      configurable: true,
      value() { throw new Error("storage full"); },
    });
    assert.equal(writeCanvasDraft(projectId, { ...base, nodes: [newer] }, base), false);
    const recovered = readCanvasDraft(base)!;
    assert.equal(recovered.stale, true);
    assert.deepEqual(recovered.conflicts, []);
    assert.deepEqual(recovered.merged.nodes.map((node: { id: string }) => node.id), [older.id]);
    assert.equal(hasCanvasDraft(projectId), true);
    const conflicting = readCanvasDraft({ ...base, nodes: [{ ...older, data: { ...older.data, title: "Remote rename" } }] })!;
    assert.equal(conflicting.stale, true);
    assert.equal(conflicting.conflicts.length, 1);
    assert.equal(hasCanvasDraft(projectId), true);
  } finally {
    Reflect.deleteProperty(sessionStorage, "setItem");
    clearCanvasDraft(projectId);
  }
});

test("a second canvas backup that hits quota keeps the older draft marked stale until a retry replaces it", async () => {
  const projectId = crypto.randomUUID();
  const base = document(projectId);
  const older = createNode("text", undefined, { title: "Older backup", text: "short" });
  const newer = createNode("text", undefined, { title: "Newer edits", text: "larger payload ".repeat(400) });
  const olderDocument = { ...base, nodes: [older] };
  const newerDocument = { ...base, nodes: [newer] };
  assert.equal(writeCanvasDraft(projectId, olderDocument, base), true);
  const key = Array.from({ length: sessionStorage.length }, (_, index) => sessionStorage.key(index)!)
    .find(candidate => candidate.includes(projectId) && candidate.includes("canvasDraft"))!;
  const firstRaw = sessionStorage.getItem(key)!;
  assert.ok(firstRaw.includes('"stale":false'));
  const setItem = sessionStorage.setItem;
  let quota = true;
  Object.defineProperty(sessionStorage, "setItem", {
    configurable: true,
    value(storageKey: string, value: string) {
      if (quota && value.length > firstRaw.length) throw new Error("quota exceeded");
      return setItem.call(sessionStorage, storageKey, value);
    },
  });
  try {
    assert.equal(writeCanvasDraft(projectId, newerDocument, base), false);
    assert.ok(sessionStorage.getItem(key)!.includes('"stale":true'));
    const reloaded = await import(`../../../apps/web/src/backend/workspaceDrafts.ts?stale=${projectId}`);
    const recovered = reloaded.readCanvasDraft(base)!;
    assert.equal(recovered.stale, true);
    assert.deepEqual(recovered.merged.nodes.map((node: { id: string }) => node.id), [older.id]);
    assert.equal(hasCanvasDraft(projectId), true);
    assert.ok(sessionStorage.getItem(key)!.includes('"stale":true'));
    quota = false;
    assert.equal(writeCanvasDraft(projectId, newerDocument, base), true);
    assert.ok(sessionStorage.getItem(key)!.includes('"stale":false'));
    const reloadedRetry = await import(`../../../apps/web/src/backend/workspaceDrafts.ts?stale-retry=${projectId}`);
    const retried = reloadedRetry.readCanvasDraft(base)!;
    assert.equal(retried.stale, false);
    assert.deepEqual(retried.merged.nodes.map((node: { id: string }) => node.id), [newer.id]);
    assert.equal(retried.merged.nodes[0].data.text, newer.data.text);
  } finally {
    Reflect.deleteProperty(sessionStorage, "setItem");
    clearCanvasDraft(projectId);
  }
});

test("a failed discard leaves an older backup pending and rechecks later server edits on restore", async () => {
  const projectId = crypto.randomUUID();
  const node = createNode("text", undefined, { title: "Original" });
  const base = { ...document(projectId), nodes: [node] };
  const rename = (title: string) => ({ ...base, nodes: [{ ...node, data: { ...node.data, title } }] });
  assert.ok(writeCanvasDraft(projectId, rename("Backup"), base));
  try {
    Object.defineProperty(sessionStorage, "setItem", {
      configurable: true, value() { throw new Error("quota exceeded"); },
    });
    assert.equal(writeCanvasDraft(projectId, rename("Later"), base), false);
    Object.defineProperty(sessionStorage, "removeItem", {
      configurable: true, value() { throw new Error("storage unavailable"); },
    });
    assert.equal(clearCanvasDraft(projectId), false);
    const rebased = readCanvasDraft(base)!;
    assert.equal(rebased.stale, true);
    assert.deepEqual(rebased.conflicts, []);
    const checked = await checkConflictChoices({ projectId, rebased }, {}, rename("Server"));
    assert.equal(checked.conflicts[0].remoteNode?.data.title, "Server");
    assert.equal(checked.conflicts[0].localNode?.data.title, "Backup");
  } finally {
    Reflect.deleteProperty(sessionStorage, "setItem");
    Reflect.deleteProperty(sessionStorage, "removeItem");
    clearCanvasDraft(projectId);
  }
});

test("a failed handoff backup warns that the older canvas draft was kept", async () => {
  const projectId = crypto.randomUUID();
  const base = document(projectId);
  const older = createNode("text", undefined, { title: "Older backup" });
  const newer = createNode("text", undefined, { title: "Newer edits", text: "newer payload" });
  installEditingState(projectId, { mode: "edit" });
  const projection = workspaceProjection(projectId);
  projection.baseline = base;
  assert.equal(writeCanvasDraft(projectId, { ...base, nodes: [older] }, base), true);
  const setItem = sessionStorage.setItem;
  Object.defineProperty(sessionStorage, "setItem", {
    configurable: true,
    value(storageKey: string, value: string) {
      if (value.includes("newer payload")) throw new Error("quota exceeded");
      return setItem.call(sessionStorage, storageKey, value);
    },
  });
  const notifications: string[] = [];
  try {
    const runtime = runtimeFor(projectId, { ...base, nodes: [newer] }, {
      notify: (message: string) => notifications.push(message),
      persist: async () => false,
      saveError: { current: "network failed" },
    });
    assert.deepEqual(await prepareWorkspaceHandoff(runtime), { ok: false, reason: "save_failed" });
    assert.deepEqual(notifications, [translate("zh-CN", "canvas.workspace.draft.canvasStorageFailed")]);
    const recovered = readCanvasDraft(base)!;
    assert.equal(recovered.stale, true);
    assert.deepEqual(recovered.merged.nodes.map((node: { id: string }) => node.id), [older.id]);
  } finally {
    Reflect.deleteProperty(sessionStorage, "setItem");
    clearCanvasDraft(projectId);
  }
});

test("canvas backup failure is reported when session storage is unavailable", () => {
  const session = sessionStorage;
  const projectId = crypto.randomUUID();
  const base = document(projectId);
  const edited = { ...base, nodes: [createNode("text")] };
  try {
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, get() { throw new Error("denied"); } });
    assert.equal(writeCanvasDraft(projectId, edited, base), false);
    assert.equal(readCanvasDraft(base), undefined);
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: {
      setItem() { throw new Error("storage full"); },
    } });
    assert.equal(writeCanvasDraft(projectId, edited, base), false);
  } finally {
    Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: session });
  }
});

function runtimeFor(
  projectId: string,
  projectDocument: any,
  overrides: Record<string, unknown> = {},
) {
  return {
    ready: true,
    switching: false,
    projectRenaming: false,
    interacting: false,
    subjectLibraryBusy: false,
    historyReplaying: false,
    switchPending: { current: false },
    historyRef: { current: { present: projectDocument, transaction: null } },
    pointerGesture: { current: { active: false } },
    editorSaving: { current: false },
    importAbort: { current: null },
    saveQueue: { current: { busy: false, inFlight: false } },
    saveError: { current: "" },
    persist: async () => true,
    ...overrides,
  } as any;
}

test("finishing one pending input cannot release another save or the assistant", async () => {
  const { watchPendingInput, hasPendingInput } = await import("../../../apps/web/src/backend/editSession.ts");
  const id = crypto.randomUUID();
  let uploading = false;
  const assistant = watchPendingInput(id, () => uploading);
  const first = watchPendingInput(id, () => true);
  const second = watchPendingInput(id, () => true);
  try {
    assert.equal(hasPendingInput(crypto.randomUUID()), false);
    second();
    assert.equal(hasPendingInput(id), true);
    first();
    assert.equal(hasPendingInput(id), false);
    uploading = true;
    assert.equal(hasPendingInput(id), true);
  } finally {
    first();
    second();
    assistant();
  }
  assert.equal(hasPendingInput(id), false);
});

test("a handoff cannot save the previous canvas while a committed node awaits publication", async () => {
  const { saveAndPublishCanvas, workspaceBusy } = await import("../../../apps/web/src/features/canvas/workspace/editHandoff.ts");
  const id = crypto.randomUUID();
  const before = document(id);
  const next = { ...before, nodes: [createNode("text")] };
  let acknowledge!: () => void;
  const receipt = new Promise<void>(resolve => { acknowledge = resolve; });
  const saves: CanvasDocument[] = [];
  const projection = workspaceProjection(id);
  projection.baseline = before;
  installEditingState(id, { mode: "edit" });
  const rt = runtimeFor(id, before, {
    invalidateScheduledAutosave() {},
    persist: async (doc: CanvasDocument) => {
      saves.push(doc);
      if (doc !== next) return false;
      await receipt;
      projection.baseline = doc;
      return true;
    },
  });
  const saving = saveAndPublishCanvas(rt, next, () => {
    assert.equal(workspaceBusy(rt), true);
    rt.historyRef.current.present = next;
  }, "failed");
  assert.deepEqual(await prepareWorkspaceHandoff(rt), { ok: false, reason: "busy" });
  acknowledge();
  await saving;
  assert.deepEqual(await prepareWorkspaceHandoff(rt), { ok: true });
  assert.deepEqual(saves, [next]);
  assert.equal(hasCanvasDraft(id), false);
  rt.persist = async () => false;
  await assert.rejects(saveAndPublishCanvas(rt, before, () => assert.fail(), "failed"), /failed/);
  assert.equal(workspaceBusy(rt), false);
});

test("handoff preparation rejects dragging and unresolved conflicts without saving", async () => {
  const projectId = crypto.randomUUID();
  const projectDocument = document(projectId);
  installEditingState(projectId, { mode: "edit" });
  let saves = 0;
  const busy = runtimeFor(projectId, projectDocument, {
    interacting: true,
    persist: async () => { saves += 1; return true; },
  });
  assert.deepEqual(await prepareWorkspaceHandoff(busy), { ok: false, reason: "busy" });
  setPendingRebase({
    projectId,
    rebased: { merged: projectDocument, remote: projectDocument, conflicts: [] } as any,
  });
  try {
    const conflict = runtimeFor(projectId, projectDocument, {
      persist: async () => { saves += 1; return true; },
    });
    assert.deepEqual(await prepareWorkspaceHandoff(conflict), { ok: false, reason: "conflict" });
  } finally {
    setPendingRebase(null);
  }
  assert.equal(saves, 0);
});

test("handoff preparation flushes dirty chat and canvas and keeps a local backup on save failure", async () => {
  const projectId = crypto.randomUUID();
  const saved = document(projectId, "Saved canvas");
  installEditingState(projectId, { mode: "edit" });
  const projection = workspaceProjection(projectId);
  projection.baseline = saved;
  projection.basis = {} as any;
  primeChatDraft(projectId, conversation(projectId));
  const chat = conversation(projectId);
  primeChatDraft(projectId, chat);
  rememberChat(projectId, { ...chat, draft: "typed before handoff" });

  const original = globalThis.fetch;
  let draftSaves = 0;
  try {
    globalThis.fetch = (async (url: string) => {
      assert.ok(String(url).endsWith("/assistant/draft"));
      draftSaves += 1;
      return Response.json({});
    }) as typeof fetch;
    let canvasSaves = 0;
    const edited = document(projectId, "Edited canvas");
    const clean = runtimeFor(projectId, edited, {
      persist: async (snapshot: any) => {
        canvasSaves += 1;
        projection.baseline = snapshot;
        return true;
      },
    });
    assert.deepEqual(await prepareWorkspaceHandoff(clean), { ok: true });
    assert.equal(draftSaves, 1);
    assert.equal(canvasSaves, 1);

    const failing = { ...saved, nodes: [createNode("text", undefined, { title: "Will fail" })] };
    projection.baseline = saved;
    const noChatRuntime = runtimeFor(projectId, failing, {
      persist: async () => false,
      saveError: { current: "network failed" },
    });
    assert.deepEqual(await prepareWorkspaceHandoff(noChatRuntime), { ok: false, reason: "save_failed" });
    assert.equal(readCanvasDraft(saved)?.merged.nodes[0].data.title, "Will fail");
  } finally {
    globalThis.fetch = original;
  }
});

test("a pending attachment prevents handoff and stalled saves have a deadline", async () => {
  const { watchPendingInput } = await import("../../../apps/web/src/backend/editSession.ts");
  const id = crypto.randomUUID();
  installEditingState(id, { mode: "edit" });
  const original = document(id);
  workspaceProjection(id).baseline = original;
  const current = runtimeFor(id, document(id, "New title"), { persist: () => new Promise(() => {}) });
  const stop = watchPendingInput(id, () => true);
  assert.deepEqual(await prepareWorkspaceHandoff(current, 10), { ok: false, reason: "busy" });
  stop();
  assert.deepEqual(await prepareWorkspaceHandoff(current, 10), { ok: false, reason: "timeout" });
});

test("when even marking the older backup fails, reload keeps both choices pending independently", async t => {
  const project = crypto.randomUUID();
  const saved = conversation(project);
  const base = document(project);
  const first = { ...base, nodes: [createNode("text", undefined, { title: "Older" })] };
  const second = { ...base, nodes: [createNode("text", undefined, { title: "Latest" })] };
  const state = { route: "project" };
  const previous = Object.getOwnPropertyDescriptor(globalThis, "history");
  Object.defineProperty(globalThis, "history", { configurable: true, value: {
    state, replaceState(value: unknown) { this.state = value; },
  } });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, "history", previous);
    else Reflect.deleteProperty(globalThis, "history");
  });
  primeChatDraft(project, saved);
  rememberChat(project, { ...saved, draft: "older line" });
  assert.ok(writeCanvasDraft(project, first, base));
  const denied = [sessionStorage, localStorage].map(area =>
    t.mock.method(area, "setItem", () => { throw new Error("read only"); }));
  rememberChat(project, { ...saved, draft: "latest line" });
  assert.equal(writeCanvasDraft(project, second, base), false);
  for (const method of denied) method.mock.restore();
  const chat = await import(`../../../apps/web/src/backend/chatDrafts.ts?blocked=${project}`);
  const canvas = await import(`../../../apps/web/src/backend/workspaceDrafts.ts?blocked=${project}`);
  assert.equal(chat.primeChatDraft(project, saved).draft, saved.draft);
  await assert.rejects(chat.flushChatDraft(project), { code: "revision_conflict" });
  assert.equal(canvas.readCanvasDraft(base)?.stale, true);
  assert.equal(chat.resolveChatDraft(project, false)?.draft, saved.draft);
  assert.equal(canvas.readCanvasDraft(base)?.stale, true);
  assert.ok(canvas.writeCanvasDraft(project, second, base));
  assert.equal(canvas.readCanvasDraft(base)?.stale, false);
  assert.deepEqual(history.state, state);
  assert.ok(canvas.clearCanvasDraft(project));
});
