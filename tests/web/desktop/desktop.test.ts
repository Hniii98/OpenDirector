import test from "node:test";
import assert from "node:assert/strict";
import { desktopExportStarted, linkedOriginalState, type DesktopBridge, type MediaTask } from "../../../apps/web/src/desktop.ts";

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
});

test("retrying a linked original clears whole-file fallback state", async () => {
  const { nextWholeFileSource } = await import("../../../apps/web/src/desktop.ts");
  const src = "opendirector-asset://proj/asset";
  assert.equal(nextWholeFileSource(true, src), src);
  assert.equal(nextWholeFileSource(false, src), undefined);
  assert.equal(nextWholeFileSource(true, undefined), undefined);
});
