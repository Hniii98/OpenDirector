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

test("assetBoundOnCanvas checks direct target binding and newly created items", () => {
  const snapshot = {
    canvasItems: [
      { id: "n1", visible: true, binding: { role: "material", objectRef: { objectType: "asset", assetId: "a1" } } },
      { id: "n2", visible: true, binding: { role: "empty" } },
      { id: "n3", visible: false, binding: { role: "material", objectRef: { objectType: "asset", assetId: "a3" } } },
    ],
  };
  assert.equal(assetBoundOnCanvas(snapshot, "a1", "n1"), true);
  assert.equal(assetBoundOnCanvas(snapshot, "a2", "n1"), false);
  assert.equal(assetBoundOnCanvas(snapshot, "a1", "n2"), false);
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

test("unresolved selection scheduler reconciles entries recorded after workspace unmount and remount", async () => {
  const { createUnresolvedSelectionScheduler } = await import("../../../apps/web/src/desktop.ts");
  let listCalls = 0;
  const cancelled: Array<{ base: string; id: string }> = [];
  const adopted: string[] = [];
  const lateTask: MediaTask = {
    importId: "imp-late-remount",
    assetId: "asset-late",
    selectionId: "sel-late-remount",
    name: "late.mp4",
    kind: "video",
    bytesRead: 4,
    preview: false,
    retryable: false,
    status: "preparing",
  };
  const scheduler = createUnresolvedSelectionScheduler({
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    ttlMs: 5_000,
    list: async () => {
      listCalls += 1;
      if (listCalls === 1) throw new Error("temporary 500");
      if (listCalls === 2) return [];
      return [lateTask];
    },
    cancel: async (base, id) => {
      cancelled.push({ base, id });
    },
    refresh: async () => {},
  });
  try {
    let hookAUnmounted = false;
    const detachA = scheduler.attach({
      accepts: (project) => project === "proj-a",
      adopt: async () => {
        adopted.push("hook-a");
      },
    });
    detachA();
    hookAUnmounted = true;
    const detachB = scheduler.attach({
      accepts: (project) => project === "proj-b",
      adopt: async () => {
        adopted.push("hook-b");
      },
    });
    assert.equal(scheduler.size(), 0);
    scheduler.remember({
      selectionId: "sel-late-remount",
      originProject: "proj-a",
      originBase: "/creation/projects/proj-a",
      stale: () => hookAUnmounted,
    });
    const deadline = Date.now() + 2_000;
    while (!cancelled.length && Date.now() < deadline) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.deepEqual(cancelled, [{ base: "/creation/projects/proj-a", id: "imp-late-remount" }]);
    assert.deepEqual(adopted, []);
    assert.equal(scheduler.size(), 0);
    detachB();

    listCalls = 2;
    cancelled.length = 0;
    scheduler.remember({
      selectionId: "sel-late-remount",
      originProject: "proj-a",
      originBase: "/creation/projects/proj-a",
      stale: () => true,
    });
    const deadlineNoHook = Date.now() + 2_000;
    while (!cancelled.length && Date.now() < deadlineNoHook) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.deepEqual(cancelled, [{ base: "/creation/projects/proj-a", id: "imp-late-remount" }]);
    assert.equal(scheduler.size(), 0);

    listCalls = 2;
    cancelled.length = 0;
    const freshAdopted: string[] = [];
    const detachFresh = scheduler.attach({
      accepts: (project) => project === "proj-a",
      adopt: async (orphans) => {
        freshAdopted.push(...orphans.map((task) => task.importId));
      },
    });
    scheduler.remember({
      selectionId: "sel-late-remount",
      originProject: "proj-a",
      originBase: "/creation/projects/proj-a",
      stale: () => false,
    });
    const deadlineFresh = Date.now() + 2_000;
    while (!freshAdopted.length && Date.now() < deadlineFresh) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.deepEqual(freshAdopted, ["imp-late-remount"]);
    assert.deepEqual(cancelled, []);
    assert.equal(scheduler.size(), 0);
    detachFresh();
  } finally {
    scheduler.dispose();
  }
});

test("unresolved selection scheduler retains transient cancel failures, stops on terminal errors, and bounds list stalls", async () => {
  const { createUnresolvedSelectionScheduler } = await import("../../../apps/web/src/desktop.ts");
  const baseTask = (importId: string, selectionId: string, status: MediaTask["status"] = "preparing"): MediaTask => ({
    importId,
    assetId: "asset-" + importId,
    selectionId,
    name: importId + ".mp4",
    kind: "video",
    bytesRead: 4,
    preview: false,
    retryable: false,
    status,
  });

  const attempts: string[] = [];
  let refreshes = 0;
  const scheduler = createUnresolvedSelectionScheduler({
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    ttlMs: 5_000,
    list: async (originBase) => {
      if (originBase.endsWith("proj-transient")) return [baseTask("imp-tr", "sel-tr")];
      if (originBase.endsWith("proj-409")) return [baseTask("imp-409", "sel-409")];
      if (originBase.endsWith("proj-404")) return [baseTask("imp-404", "sel-404")];
      if (originBase.endsWith("proj-done")) return [baseTask("imp-done", "sel-done", "completed")];
      return [];
    },
    cancel: async (_base, id) => {
      attempts.push(id);
      if (id === "imp-tr" && attempts.filter((x) => x === "imp-tr").length === 1) {
        throw Object.assign(new Error("transient 500"), { status: 500, code: "storage_unavailable" });
      }
      if (id === "imp-direct" && attempts.filter((x) => x === "imp-direct").length === 1) {
        throw new Error("network blip");
      }
      if (id === "imp-409") {
        throw Object.assign(new Error("import_closed"), { status: 409, code: "import_closed" });
      }
      if (id === "imp-404") {
        throw Object.assign(new Error("missing_object"), { status: 404, code: "missing_object" });
      }
    },
    refresh: async () => {
      refreshes += 1;
    },
  });
  try {
    scheduler.remember({
      selectionId: "sel-tr",
      originProject: "proj-transient",
      originBase: "/creation/projects/proj-transient",
      stale: () => true,
    });
    scheduler.wake();
    const deadlineTr = Date.now() + 2_000;
    while (attempts.filter((x) => x === "imp-tr").length < 2 && Date.now() < deadlineTr) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(attempts.filter((x) => x === "imp-tr").length, 2);
    assert.equal(scheduler.size(), 0);

    attempts.length = 0;
    refreshes = 0;
    scheduler.remember({
      selectionId: "sel-409",
      originProject: "proj-409",
      originBase: "/creation/projects/proj-409",
      stale: () => true,
    });
    scheduler.remember({
      selectionId: "sel-404",
      originProject: "proj-404",
      originBase: "/creation/projects/proj-404",
      stale: () => true,
    });
    scheduler.remember({
      selectionId: "sel-done",
      originProject: "proj-done",
      originBase: "/creation/projects/proj-done",
      stale: () => true,
    });
    scheduler.wake();
    const deadlineTerm = Date.now() + 2_000;
    while (scheduler.size() > 0 && Date.now() < deadlineTerm) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    await new Promise((resolve) => setTimeout(resolve, 60));
    assert.equal(attempts.filter((x) => x === "imp-409").length, 1);
    assert.equal(attempts.filter((x) => x === "imp-404").length, 1);
    assert.equal(attempts.filter((x) => x === "imp-done").length, 0);
    assert.ok(refreshes >= 3);
    assert.equal(scheduler.size(), 0);

    attempts.length = 0;
    await scheduler.cancel("proj-direct", "/creation/projects/proj-direct", [baseTask("imp-direct", "sel-direct")]);
    assert.equal(scheduler.size(), 1);
    const deadlineDirect = Date.now() + 2_000;
    while (scheduler.size() > 0 && Date.now() < deadlineDirect) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(attempts.filter((x) => x === "imp-direct").length, 2);
    assert.equal(scheduler.size(), 0);
  } finally {
    scheduler.dispose();
  }

  const cancelledOther: string[] = [];
  const stalledScheduler = createUnresolvedSelectionScheduler({
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    requestTimeoutMs: 40,
    ttlMs: 5_000,
    list: async (originBase) => {
      if (originBase.endsWith("proj-stall")) return new Promise<MediaTask[]>(() => {});
      return [baseTask("imp-other", "sel-other")];
    },
    cancel: async (_base, id) => {
      cancelledOther.push(id);
    },
    refresh: async () => {},
  });
  try {
    stalledScheduler.remember({
      selectionId: "sel-stall",
      originProject: "proj-stall",
      originBase: "/creation/projects/proj-stall",
      stale: () => true,
    });
    stalledScheduler.remember({
      selectionId: "sel-other",
      originProject: "proj-other",
      originBase: "/creation/projects/proj-other",
      stale: () => true,
    });
    stalledScheduler.wake();
    const deadlineOther = Date.now() + 2_000;
    while (!cancelledOther.length && Date.now() < deadlineOther) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.deepEqual(cancelledOther, ["imp-other"]);
  } finally {
    stalledScheduler.dispose();
  }

  let deleteASignalAborted = false;
  let deleteAAttempts = 0;
  let deleteBAttempts = 0;
  const stalledDeleteScheduler = createUnresolvedSelectionScheduler({
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    requestTimeoutMs: 40,
    ttlMs: 5_000,
    list: async (originBase) => {
      if (originBase.endsWith("proj-del-a")) return [baseTask("imp-del-a", "sel-del-a")];
      return [baseTask("imp-del-b", "sel-del-b")];
    },
    cancel: async (_base, id, signal) => {
      if (id === "imp-del-a") {
        deleteAAttempts += 1;
        if (deleteAAttempts === 1) {
          return new Promise<void>(() => {
            signal?.addEventListener("abort", () => { deleteASignalAborted = true; }, { once: true });
          });
        }
        return;
      }
      deleteBAttempts += 1;
    },
    refresh: async () => {},
  });
  try {
    stalledDeleteScheduler.remember({
      selectionId: "sel-del-a",
      originProject: "proj-del-a",
      originBase: "/creation/projects/proj-del-a",
      stale: () => true,
    });
    stalledDeleteScheduler.remember({
      selectionId: "sel-del-b",
      originProject: "proj-del-b",
      originBase: "/creation/projects/proj-del-b",
      stale: () => true,
    });
    stalledDeleteScheduler.wake();
    const deadlineDel = Date.now() + 2_000;
    while ((deleteBAttempts < 1 || deleteAAttempts < 2 || stalledDeleteScheduler.size() > 0) && Date.now() < deadlineDel) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(deleteASignalAborted, true);
    assert.equal(deleteBAttempts, 1);
    assert.equal(deleteAAttempts, 2);
    assert.equal(stalledDeleteScheduler.size(), 0);
  } finally {
    stalledDeleteScheduler.dispose();
  }

  let refreshASignalAborted = false;
  let refreshAAttempts = 0;
  let refreshDelAAttempts = 0;
  let refreshDelBAttempts = 0;
  const stalledRefreshScheduler = createUnresolvedSelectionScheduler({
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    requestTimeoutMs: 40,
    ttlMs: 5_000,
    list: async (originBase) => {
      if (originBase.endsWith("proj-ref-a")) return [baseTask("imp-ref-a", "sel-ref-a")];
      return [baseTask("imp-ref-b", "sel-ref-b")];
    },
    cancel: async (_base, id) => {
      if (id === "imp-ref-a") {
        refreshDelAAttempts += 1;
        if (refreshDelAAttempts === 1) {
          throw Object.assign(new Error("transient 500"), { status: 500 });
        }
        return;
      }
      refreshDelBAttempts += 1;
    },
    refresh: async (originProject, signal) => {
      if (originProject === "proj-ref-a") {
        refreshAAttempts += 1;
        return new Promise<void>(() => {
          signal?.addEventListener("abort", () => { refreshASignalAborted = true; }, { once: true });
        });
      }
    },
  });
  try {
    stalledRefreshScheduler.remember({
      selectionId: "sel-ref-a",
      originProject: "proj-ref-a",
      originBase: "/creation/projects/proj-ref-a",
      stale: () => true,
    });
    stalledRefreshScheduler.remember({
      selectionId: "sel-ref-b",
      originProject: "proj-ref-b",
      originBase: "/creation/projects/proj-ref-b",
      stale: () => true,
    });
    stalledRefreshScheduler.wake();
    const deadlineRef = Date.now() + 2_000;
    while ((refreshDelBAttempts < 1 || refreshDelAAttempts < 2 || stalledRefreshScheduler.size() > 0) && Date.now() < deadlineRef) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.ok(refreshAAttempts >= 1);
    assert.equal(refreshASignalAborted, true);
    assert.equal(refreshDelBAttempts, 1);
    assert.equal(refreshDelAAttempts, 2);
    assert.equal(stalledRefreshScheduler.size(), 0);
  } finally {
    stalledRefreshScheduler.dispose();
  }

  const queueAttempts = new Map<string, number>();
  const queueScheduler = createUnresolvedSelectionScheduler({
    maxEntries: 3,
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    ttlMs: 5_000,
    list: async () => [],
    cancel: async (_base, id) => {
      const count = (queueAttempts.get(id) ?? 0) + 1;
      queueAttempts.set(id, count);
      if (count === 1) throw Object.assign(new Error("transient 500"), { status: 500 });
    },
    refresh: async () => {},
  });
  try {
    await queueScheduler.cancel("proj-q", "/creation/projects/proj-q", [baseTask("imp-cancel-1", "sel-c1")]);
    queueScheduler.remember({
      selectionId: "sel-d1",
      originProject: "proj-d1",
      originBase: "/creation/projects/proj-d1",
      stale: () => true,
    });
    queueScheduler.remember({
      selectionId: "sel-d2",
      originProject: "proj-d2",
      originBase: "/creation/projects/proj-d2",
      stale: () => true,
    });
    queueScheduler.remember({
      selectionId: "sel-d3",
      originProject: "proj-d3",
      originBase: "/creation/projects/proj-d3",
      stale: () => true,
    });
    queueScheduler.remember({
      selectionId: "sel-d4",
      originProject: "proj-d4",
      originBase: "/creation/projects/proj-d4",
      stale: () => true,
    });
    assert.equal(queueScheduler.size(), 3);
    queueScheduler.wake();
    const deadlineQueue = Date.now() + 2_000;
    while ((queueAttempts.get("imp-cancel-1") ?? 0) < 2 && Date.now() < deadlineQueue) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(queueAttempts.get("imp-cancel-1"), 2);
  } finally {
    queueScheduler.dispose();
  }

  const fullCancelAttempts = new Map<string, number>();
  const fullCancelScheduler = createUnresolvedSelectionScheduler({
    maxEntries: 2,
    initialBackoffMs: 10,
    maxBackoffMs: 25,
    ttlMs: 5_000,
    list: async () => [],
    cancel: async (_base, id) => {
      const count = (fullCancelAttempts.get(id) ?? 0) + 1;
      fullCancelAttempts.set(id, count);
      if (count === 1) throw Object.assign(new Error("transient 500"), { status: 500 });
    },
    refresh: async () => {},
  });
  try {
    await fullCancelScheduler.cancel("proj-fc", "/creation/projects/proj-fc", [
      baseTask("imp-c1", "sel-fc1"),
      baseTask("imp-c2", "sel-fc2"),
    ]);
    assert.equal(fullCancelScheduler.size(), 2);
    fullCancelScheduler.remember({
      selectionId: "sel-overflow",
      originProject: "proj-overflow",
      originBase: "/creation/projects/proj-overflow",
      stale: () => true,
    });
    assert.equal(fullCancelScheduler.size(), 2);
    await fullCancelScheduler.cancel("proj-fc", "/creation/projects/proj-fc", [
      baseTask("imp-c3", "sel-fc3"),
    ]);
    assert.equal(fullCancelScheduler.size(), 3);
    fullCancelScheduler.wake();
    const deadlineFull = Date.now() + 2_000;
    while (
      ((fullCancelAttempts.get("imp-c1") ?? 0) < 2 ||
        (fullCancelAttempts.get("imp-c2") ?? 0) < 2 ||
        (fullCancelAttempts.get("imp-c3") ?? 0) < 2 ||
        fullCancelScheduler.size() > 0) &&
      Date.now() < deadlineFull
    ) {
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
    assert.equal(fullCancelAttempts.get("imp-c1"), 2);
    assert.equal(fullCancelAttempts.get("imp-c2"), 2);
    assert.equal(fullCancelAttempts.get("imp-c3"), 2);
    assert.equal(fullCancelScheduler.size(), 0);
  } finally {
    fullCancelScheduler.dispose();
  }
});

test("active orphan adoption refresh timeout retains reconciliation and unblocks other cancels", async (t) => {
  const { createUnresolvedSelectionScheduler } = await import("../../../apps/web/src/desktop.ts");
  const baseTask = (importId: string, selectionId: string, status: MediaTask["status"] = "preparing"): MediaTask => ({
    importId,
    assetId: "asset-" + importId,
    selectionId,
    name: importId + ".mp4",
    kind: "video",
    bytesRead: 4,
    preview: false,
    retryable: false,
    status,
  });

  await t.test("stalled shared canvas GET aborts, retains discover, unblocks pending cancel, then adopts on recovery", async () => {
    let adoptRefreshAttempts = 0;
    let adoptRefreshAborted = false;
    let allowAdoptRefresh = false;
    let cancelBAttempts = 0;
    const sharedPendingRefresh = new Promise<void>(() => {});
    const adopted: MediaTask[][] = [];
    const adoptScheduler = createUnresolvedSelectionScheduler({
      initialBackoffMs: 10,
      maxBackoffMs: 120,
      requestTimeoutMs: 40,
      ttlMs: 5_000,
      list: async (originBase) => {
        if (originBase.endsWith("proj-adopt-a")) return [baseTask("imp-adopt-a", "sel-adopt-a", "registered")];
        return [];
      },
      cancel: async (_base, id) => {
        if (id === "imp-cancel-b") {
          cancelBAttempts += 1;
          if (cancelBAttempts === 1) throw Object.assign(new Error("transient 500"), { status: 500 });
        }
      },
      refresh: async (originProject, signal) => {
        if (originProject === "proj-adopt-a") {
          adoptRefreshAttempts += 1;
          if (!allowAdoptRefresh) {
            return new Promise<void>((resolve, reject) => {
              const onAbort = () => {
                adoptRefreshAborted = true;
                reject(new DOMException("Aborted", "AbortError"));
              };
              if (signal?.aborted) {
                onAbort();
                return;
              }
              signal?.addEventListener("abort", onAbort, { once: true });
              void sharedPendingRefresh.then(resolve, reject);
            });
          }
        }
      },
    });
    const detachAdopt = adoptScheduler.attach({
      accepts: (originProject) => originProject === "proj-adopt-a",
      adopt: async (orphans) => {
        adopted.push(orphans);
      },
    });
    try {
      await adoptScheduler.cancel("proj-cancel-b", "/creation/projects/proj-cancel-b", [
        baseTask("imp-cancel-b", "sel-cancel-b"),
      ]);
      assert.equal(adoptScheduler.size(), 1);
      adoptScheduler.remember({
        selectionId: "sel-adopt-a",
        originProject: "proj-adopt-a",
        originBase: "/creation/projects/proj-adopt-a",
        stale: () => false,
      });
      adoptScheduler.wake();
      const deadlineUnblock = Date.now() + 2_000;
      while ((!adoptRefreshAborted || cancelBAttempts < 2) && Date.now() < deadlineUnblock) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      assert.ok(adoptRefreshAttempts >= 1);
      assert.equal(adoptRefreshAborted, true);
      assert.equal(cancelBAttempts, 2);
      assert.equal(adopted.length, 0);
      assert.equal(adoptScheduler.size(), 1);

      allowAdoptRefresh = true;
      adoptScheduler.wake();
      const deadlineAdopt = Date.now() + 2_000;
      while (adoptScheduler.size() > 0 && Date.now() < deadlineAdopt) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      assert.equal(adoptScheduler.size(), 0);
      assert.equal(adopted.length, 1);
      assert.deepEqual(adopted[0].map((task) => task.importId), ["imp-adopt-a"]);
    } finally {
      detachAdopt();
      adoptScheduler.dispose();
    }
  });

  await t.test("selection becoming stale during adoption refresh cancels instead of adopting", async () => {
    let staleFlag = false;
    const staleCancelled: string[] = [];
    const staleAdopted: MediaTask[][] = [];
    const staleDuringRefreshScheduler = createUnresolvedSelectionScheduler({
      initialBackoffMs: 10,
      maxBackoffMs: 25,
      requestTimeoutMs: 200,
      ttlMs: 5_000,
      list: async () => [baseTask("imp-stale-mid", "sel-stale-mid", "registered")],
      cancel: async (_base, id) => {
        staleCancelled.push(id);
      },
      refresh: async (originProject) => {
        if (originProject === "proj-stale-mid") {
          staleFlag = true;
        }
      },
    });
    const detachStale = staleDuringRefreshScheduler.attach({
      accepts: (originProject) => originProject === "proj-stale-mid",
      adopt: async (orphans) => {
        staleAdopted.push(orphans);
      },
    });
    try {
      staleDuringRefreshScheduler.remember({
        selectionId: "sel-stale-mid",
        originProject: "proj-stale-mid",
        originBase: "/creation/projects/proj-stale-mid",
        stale: () => staleFlag,
      });
      staleDuringRefreshScheduler.wake();
      const deadlineStale = Date.now() + 2_000;
      while (staleDuringRefreshScheduler.size() > 0 && Date.now() < deadlineStale) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      assert.equal(staleAdopted.length, 0);
      assert.deepEqual(staleCancelled, ["imp-stale-mid"]);
      assert.equal(staleDuringRefreshScheduler.size(), 0);
    } finally {
      detachStale();
      staleDuringRefreshScheduler.dispose();
    }
  });

  await t.test("selection becoming stale during a failing adoption refresh cancels immediately", async () => {
    let staleFlag = false;
    const cancelled: string[] = [];
    const adopted: MediaTask[][] = [];
    const scheduler = createUnresolvedSelectionScheduler({
      initialBackoffMs: 5_000,
      maxBackoffMs: 5_000,
      requestTimeoutMs: 200,
      ttlMs: 10_000,
      list: async () => [baseTask("imp-stale-fail", "sel-stale-fail", "registered")],
      cancel: async (_base, id) => {
        cancelled.push(id);
      },
      refresh: async (originProject) => {
        if (originProject === "proj-stale-fail") {
          staleFlag = true;
          throw new Error("refresh_failed");
        }
      },
    });
    const detach = scheduler.attach({
      accepts: (originProject) => originProject === "proj-stale-fail",
      adopt: async (orphans) => {
        adopted.push(orphans);
      },
    });
    try {
      scheduler.remember({
        selectionId: "sel-stale-fail",
        originProject: "proj-stale-fail",
        originBase: "/creation/projects/proj-stale-fail",
        stale: () => staleFlag,
      });
      scheduler.wake();
      const deadline = Date.now() + 1_000;
      while (scheduler.size() > 0 && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      assert.equal(adopted.length, 0);
      assert.deepEqual(cancelled, ["imp-stale-fail"]);
      assert.equal(scheduler.size(), 0);
    } finally {
      detach();
      scheduler.dispose();
    }
  });

  await t.test("stalled activeHook.adopt aborts at requestTimeoutMs, unblocks cancels, and retains discover", async () => {
    let adoptSignalAborted = false;
    let adoptCancelBAttempts = 0;
    const stalledHookScheduler = createUnresolvedSelectionScheduler({
      initialBackoffMs: 10,
      maxBackoffMs: 120,
      requestTimeoutMs: 40,
      ttlMs: 5_000,
      list: async () => [baseTask("imp-hook-stall", "sel-hook-stall", "preparing")],
      cancel: async (_base, id) => {
        if (id === "imp-hook-cancel-b") {
          adoptCancelBAttempts += 1;
          if (adoptCancelBAttempts === 1) throw Object.assign(new Error("transient 500"), { status: 500 });
        }
      },
      refresh: async () => {},
    });
    const detachHook = stalledHookScheduler.attach({
      accepts: (originProject) => originProject === "proj-hook-stall",
      adopt: async (_orphans, _originProject, _originBase, _isStale, signal) => {
        return new Promise<void>(() => {
          signal?.addEventListener("abort", () => { adoptSignalAborted = true; }, { once: true });
        });
      },
    });
    try {
      await stalledHookScheduler.cancel("proj-hook-cancel-b", "/creation/projects/proj-hook-cancel-b", [
        baseTask("imp-hook-cancel-b", "sel-hook-cancel-b"),
      ]);
      assert.equal(stalledHookScheduler.size(), 1);
      stalledHookScheduler.remember({
        selectionId: "sel-hook-stall",
        originProject: "proj-hook-stall",
        originBase: "/creation/projects/proj-hook-stall",
        stale: () => false,
      });
      stalledHookScheduler.wake();
      const deadlineHook = Date.now() + 2_000;
      while ((!adoptSignalAborted || adoptCancelBAttempts < 2) && Date.now() < deadlineHook) {
        await new Promise((resolve) => setTimeout(resolve, 10));
      }
      assert.equal(adoptSignalAborted, true);
      assert.equal(adoptCancelBAttempts, 2);
      assert.equal(stalledHookScheduler.size(), 1);
      assert.equal(stalledHookScheduler.hasFor("/creation/projects/proj-hook-stall"), true);
    } finally {
      detachHook();
      stalledHookScheduler.dispose();
    }
  });
});
