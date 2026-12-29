import test from "node:test";
import assert from "node:assert/strict";
import { assetBoundOnCanvas, desktopExportStarted, linkedOriginalState, type DesktopBridge, type MediaTask } from "../../../apps/web/src/desktop.ts";

test("overlapping exports keep desktop shutdown protection until the last export finishes", () => {
  const states: boolean[] = [];
  const previous = Object.getOwnPropertyDescriptor(globalThis, "window");
  const bridge: DesktopBridge = { registerSession: () => {}, setLocale: () => {}, setExporting: value => states.push(value) };
  Object.defineProperty(globalThis, "window", { configurable: true, value: { opendirectorDesktop: bridge } });
  try {
    const first = desktopExportStarted();
    const second = desktopExportStarted();
    first(); first(); second();
    assert.deepEqual(states, [true, true, true, false]);
  } finally {
    if (previous) Object.defineProperty(globalThis, "window", previous);
    else Reflect.deleteProperty(globalThis, "window");
  }
});

test("published media can relink before activation and retains its live status after a bad candidate", () => {
  const task: MediaTask = { importId: "i", assetId: "a", name: "a.mp4", kind: "video", status: "registered",
    bytesRead: 10, preview: false, retryable: true, errorCode: "source_offline" };
  assert.ok(linkedOriginalState("unbound", task).visible);
  assert.ok(!linkedOriginalState("unbound", { ...task, status: "registering" }).visible);
  const state = linkedOriginalState("online", undefined, {
    operationId: "o", assetId: "a", status: "failed", errorCode: "content_changed",
  });
  assert.equal(state.status, "online");
  assert.equal(state.error, "content_changed");
  assert.equal(state.mismatch, true);
  assert.equal(state.busy, false);
  const offlineMismatch = linkedOriginalState("offline", undefined, {
    operationId: "o2", assetId: "a", status: "failed", errorCode: "content_changed", action: "file",
  });
  assert.equal(offlineMismatch.mismatch, true);
  const consolidateFail = linkedOriginalState("online", undefined, {
    operationId: "o3", assetId: "a", status: "failed", errorCode: "content_changed", action: "consolidate",
  });
  assert.equal(consolidateFail.mismatch, false);
  assert.equal(linkedOriginalState("online", { ...task, status: "failed", errorCode: "placement" }).visible, true);
  assert.equal(linkedOriginalState("online", { ...task, status: "failed", errorCode: "source_offline" }).visible, false);
});

test("assetBoundOnCanvas checks direct target binding, subject documents, and newly created items", () => {
  const snapshot = {
    canvasItems: [
      { id: "n1", visible: true, binding: { objectRef: { assetId: "a1" } } },
      { id: "n2", visible: true, binding: { objectRef: { documentId: "doc1" } } },
      { id: "n3", visible: false, binding: { objectRef: { assetId: "a3" } } },
    ],
    documents: [{ id: "doc1", data: { main: { assetId: "a2" } } }],
  };
  assert.equal(assetBoundOnCanvas(snapshot, "a1", "n1"), true);
  assert.equal(assetBoundOnCanvas(snapshot, "a2", "n1"), false);
  assert.equal(assetBoundOnCanvas(snapshot, "a2", "n2"), true);
  assert.equal(assetBoundOnCanvas(snapshot, "a1", undefined, new Set(["n1"])), false);
  assert.equal(assetBoundOnCanvas(snapshot, "a1", undefined, new Set()), true);
  assert.equal(assetBoundOnCanvas(snapshot, "a3", undefined, new Set()), false);
});

test("retrying a linked original clears whole-file fallback state", async () => {
  const { nextWholeFileSource } = await import("../../../apps/web/src/desktop.ts");
  const src = "opendirector-asset://proj/asset";
  assert.equal(nextWholeFileSource(true, src), src);
  assert.equal(nextWholeFileSource(false, src), undefined);
  assert.equal(nextWholeFileSource(true, undefined), undefined);
});

test("mixed desktop imports preserve reference target and indices and abort remainder on switch, A->B->A, or shared abort", async () => {
  const { runMixedDesktopImport, nextLinkedSelection } = await import("../../../apps/web/src/features/media-tools/editorMedia.ts");
  const files = [
    new File(["v"], "clip.mp4", { type: "video/mp4" }),
    new File(["t"], "notes.txt", { type: "text/plain" }),
    new File(["i"], "frame.png", { type: "image/png" }),
  ];
  let current = "proj-a";
  let version = 1;
  const controller1 = new AbortController();
  const seen: unknown[] = [];
  await runMixedDesktopImport({
    files,
    project: "proj-a",
    refTarget: "gen-node-1",
    signal: controller1.signal,
    isCurrent: () => current === "proj-a" && version === 1,
    startOriginals: async (originals, context) => {
      seen.push({ kind: "originals", project: context.project, refTarget: context.refTarget, items: originals.map((o) => [o.index, o.file.name]) });
      return true;
    },
    importManaged: async (managed, context) => {
      seen.push({ kind: "managed", project: context.project, refTarget: context.refTarget, items: managed.map((m) => [m.index, m.file.name]) });
      return true;
    },
  });
  assert.deepEqual(seen, [
    { kind: "originals", project: "proj-a", refTarget: "gen-node-1", items: [[0, "clip.mp4"], [2, "frame.png"]] },
    { kind: "managed", project: "proj-a", refTarget: "gen-node-1", items: [[1, "notes.txt"]] },
  ]);

  let managedCalled = false;
  const controller2 = new AbortController();
  await runMixedDesktopImport({
    files,
    project: "proj-a",
    refTarget: "gen-node-1",
    signal: controller2.signal,
    isCurrent: () => current === "proj-a" && version === 1,
    startOriginals: async () => {
      current = "proj-b";
      version += 1;
      return true;
    },
    importManaged: async () => {
      managedCalled = true;
      return true;
    },
  });
  assert.equal(managedCalled, false);

  current = "proj-a";
  const roundTripStartVersion = version;
  const controller3 = new AbortController();
  await runMixedDesktopImport({
    files,
    project: "proj-a",
    refTarget: "gen-node-1",
    signal: controller3.signal,
    isCurrent: () => current === "proj-a" && version === roundTripStartVersion,
    startOriginals: async () => {
      current = "proj-b";
      version += 1;
      current = "proj-a";
      version += 1;
      return true;
    },
    importManaged: async () => {
      managedCalled = true;
      return true;
    },
  });
  assert.equal(managedCalled, false);

  const abortVersion = version;
  const controller4 = new AbortController();
  await runMixedDesktopImport({
    files,
    project: "proj-a",
    refTarget: "gen-node-1",
    signal: controller4.signal,
    isCurrent: () => current === "proj-a" && version === abortVersion,
    startOriginals: async () => {
      controller4.abort();
      return true;
    },
    importManaged: async () => {
      managedCalled = true;
      return true;
    },
  });
  assert.equal(managedCalled, false);

  const first = nextLinkedSelection(["welcome"], ["welcome"], [], ["mp4"]);
  assert.deepEqual(first, ["mp4"]);
  const second = nextLinkedSelection(first!, ["welcome"], first!, ["wav"]);
  assert.deepEqual(second, ["mp4", "wav"]);
  const third = nextLinkedSelection(second!, ["welcome"], second!, ["png"]);
  assert.deepEqual(third, ["mp4", "wav", "png"]);
  assert.equal(nextLinkedSelection(["other"], ["welcome"], second!, ["png"]), null);
});

test("late linked selections cancel pending tasks and refresh when already registered or cancel fails", async () => {
  const { reconcileLateLinkedSelection } = await import("../../../apps/web/src/desktop.ts");
  const cancelled: string[] = [];
  let refreshes = 0;
  const tasks: MediaTask[] = [
    { importId: "imp-1", assetId: "a1", name: "a.mp4", kind: "video", status: "preparing", bytesRead: 1, preview: false, retryable: false },
    { importId: "imp-2", assetId: "a2", name: "b.mp4", kind: "video", status: "registered", bytesRead: 2, preview: false, retryable: false },
  ];
  await reconcileLateLinkedSelection(
    tasks,
    async (id) => {
      cancelled.push(id);
      if (id === "imp-2") throw new Error("import_closed");
    },
    async () => { refreshes += 1; },
  );
  assert.deepEqual(cancelled.sort(), ["imp-1", "imp-2"]);
  assert.equal(refreshes, 1);

  refreshes = 0;
  cancelled.length = 0;
  await reconcileLateLinkedSelection(
    [tasks[0]!],
    async (id) => { cancelled.push(id); },
    async () => { refreshes += 1; },
  );
  assert.deepEqual(cancelled, ["imp-1"]);
  assert.equal(refreshes, 0);
});

test("linked video retry re-issues streaming immediately without whole-file fallback", async () => {
  const { resolvePlaybackMedia } = await import("../../../apps/web/src/desktop.ts");
  let streamCalls = 0;
  let blobCalls = 0;
  const firstRetry = await resolvePlaybackMedia({
    pinned: true,
    linkedEnabled: true,
    wholeFile: true,
    stream: async () => {
      streamCalls += 1;
      return "opendirector://app/_video/recovered";
    },
    isLinked: async () => true,
    wholeFileUrl: async () => {
      blobCalls += 1;
      return "blob:never";
    },
  });
  assert.deepEqual(firstRetry, { src: "opendirector://app/_video/recovered", streaming: true });
  assert.equal(streamCalls, 1);
  assert.equal(blobCalls, 0);

  streamCalls = 0;
  const managedFallback = await resolvePlaybackMedia({
    pinned: true,
    linkedEnabled: true,
    wholeFile: true,
    stream: async () => {
      streamCalls += 1;
      return "opendirector://app/_video/unused";
    },
    isLinked: async () => false,
    wholeFileUrl: async () => {
      blobCalls += 1;
      return "blob:managed";
    },
  });
  assert.deepEqual(managedFallback, { src: "blob:managed", streaming: false });
  assert.equal(streamCalls, 0);
  assert.equal(blobCalls, 1);
});
