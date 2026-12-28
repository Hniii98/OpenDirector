import assert from "node:assert/strict";
import test from "node:test";
import {
  attachPageDiagnostics,
  createDiagnosticsSnapshot,
  formatDiagnostics,
  withFailureDiagnostics,
  type DiagnosticState,
} from "../../browser/support/pageDiagnostics.mjs";

type Handler = (...args: unknown[]) => void;

class FakeEvents {
  private listeners = new Map<string, Handler[]>();

  on(event: string, handler: Handler) {
    const handlers = this.listeners.get(event) ?? [];
    handlers.push(handler);
    this.listeners.set(event, handlers);
    return this;
  }

  off(event: string, handler: Handler) {
    const handlers = this.listeners.get(event) ?? [];
    this.listeners.set(event, handlers.filter(entry => entry !== handler));
    return this;
  }

  emit(event: string, ...args: unknown[]) {
    for (const handler of [...(this.listeners.get(event) ?? [])]) handler(...args);
    return this;
  }

  listenerCount(event?: string) {
    if (event) return this.listeners.get(event)?.length ?? 0;
    return [...this.listeners.values()].reduce((total, handlers) => total + handlers.length, 0);
  }
}

class FakeCdp extends FakeEvents {
  sent: string[] = [];
  detached = false;
  detachCalls = 0;

  async send(method: string) {
    this.sent.push(method);
  }

  async detach() {
    this.detachCalls += 1;
    this.detached = true;
  }
}

function fakePage({
  cdp = new FakeCdp(),
  cdpError,
  newCDPSession,
  evaluate = async () => ({ viteErrorOverlay: null, loadingText: null, editMode: null }),
}: {
  cdp?: FakeCdp;
  cdpError?: Error;
  newCDPSession?: () => Promise<FakeCdp>;
  evaluate?: () => Promise<unknown>;
} = {}) {
  const page = Object.assign(new FakeEvents(), {
    context: () => ({
      newCDPSession: newCDPSession ?? (async () => {
        if (cdpError) throw cdpError;
        return cdp;
      }),
    }),
    evaluate: (_callback: unknown) => evaluate(),
  });
  return { page, cdp };
}

function fakeRequest(url: string, resourceType = "script", failure?: string) {
  return {
    url: () => url,
    method: () => "GET",
    resourceType: () => resourceType,
    failure: () => failure ? { errorText: failure } : null,
  };
}

function fakeResponse(request: ReturnType<typeof fakeRequest>, status: number) {
  return { request: () => request, status: () => status };
}

test("browser diagnostics report pending modules and Vite errors", () => {
  const state: DiagnosticState = {
    pending: new Map([
      [
        "module",
        {
          url: "http://127.0.0.1:5179/src/features/canvas/NodeInfoButton.tsx",
          method: "GET",
          resourceType: "script",
          startedAt: 1_000,
          status: null,
        },
      ],
      [
        "stream",
        {
          url: "http://127.0.0.1:5179/api/creation/projects/p/subscribe",
          method: "GET",
          resourceType: "fetch",
          startedAt: 1_100,
          status: 200,
        },
      ],
    ]),
    failed: [
      {
        url: "http://127.0.0.1:5179/src/features/canvas/Broken.tsx",
        resourceType: "script",
        error: "net::ERR_FAILED",
      },
    ],
    httpErrors: [
      {
        url: "http://127.0.0.1:5179/@fs/example/node_modules/.vite/deps/react.js?v=old",
        resourceType: "script",
        status: 504,
      },
    ],
    consoleErrors: ["Pre-transform error: Failed to load url /src/features/canvas/Missing.tsx"],
    pageErrors: ["TypeError: Failed to fetch dynamically imported module"],
  };
  const snapshot = createDiagnosticsSnapshot(state, {
    now: 4_500,
    viteErrorOverlay: "Pre-transform error: Failed to load url /src/features/canvas/Missing.tsx",
    loadingText: "Opening canvas…",
    editMode: null,
  });
  assert.deepEqual(snapshot.pendingModules, [
    {
      url: "http://127.0.0.1:5179/src/features/canvas/NodeInfoButton.tsx",
      method: "GET",
      resourceType: "script",
      status: null,
      ageMs: 3_500,
    },
  ]);
  assert.equal(snapshot.pendingModuleCount, 1);
  assert.equal(snapshot.pendingRequestCount, 1);
  assert.equal(snapshot.pendingRequests.length, 1);
  assert.equal(snapshot.pendingRequests[0]?.resourceType, "fetch");
  assert.equal(snapshot.httpErrors[0]?.status, 504);
  assert.equal(snapshot.failedRequests[0]?.error, "net::ERR_FAILED");
  assert.equal(snapshot.loadingText, "Opening canvas…");
  assert.equal(snapshot.editMode, null);
  assert.equal(snapshot.browserSnapshotError, null);
  const text = formatDiagnostics("owner reload", snapshot);
  assert.match(text, /owner reload diagnostics:/);
  assert.match(text, /NodeInfoButton\.tsx/);
  assert.match(text, /504/);
  assert.match(text, /Pre-transform error/);
  assert.match(text, /Failed to fetch dynamically imported module/);
});

test("CDP attachment bounds a blocked renderer snapshot and keeps pending modules", async () => {
  const { page, cdp } = fakePage({ evaluate: () => new Promise(() => {}) });
  const diagnostics = await attachPageDiagnostics(page);
  assert.deepEqual(cdp.sent, ["Network.enable"]);
  cdp.emit("Network.requestWillBeSent", {
    requestId: "module-pending",
    request: { url: "http://127.0.0.1:5179/src/features/canvas/NodeInfoButton.tsx", method: "GET" },
    type: "Script",
  });
  cdp.emit("Network.requestWillBeSent", {
    requestId: "module-500",
    request: { url: "http://127.0.0.1:5179/src/features/canvas/Broken.tsx", method: "GET" },
    type: "Script",
  });
  cdp.emit("Network.responseReceived", {
    requestId: "module-500",
    response: { status: 500 },
  });
  page.emit("console", { type: () => "error", text: () => "Pre-transform error: Broken.tsx" });
  const started = performance.now();
  const text = await diagnostics.describe("owner reload", { timeoutMs: 20 });
  assert.ok(performance.now() - started < 1000, "describe must be bounded when page.evaluate never resolves");
  assert.match(text, /NodeInfoButton\.tsx/);
  assert.match(text, /"status": null/);
  assert.match(text, /"status": 500/);
  assert.match(text, /Pre-transform error: Broken\.tsx/);
  assert.match(text, /page diagnostics snapshot timed out after 20ms/);
  const countBeforeDispose = diagnostics.state.pending.size;
  await diagnostics.dispose();
  assert.equal(cdp.detached, true);
  assert.equal(cdp.listenerCount(), 0);
  assert.equal(page.listenerCount(), 0);
  cdp.emit("Network.requestWillBeSent", {
    requestId: "after-dispose",
    request: { url: "http://127.0.0.1:5179/src/after.ts", method: "GET" },
    type: "Script",
  });
  assert.equal(diagnostics.state.pending.size, countBeforeDispose);
});

test("throwing evaluate keeps pending modules and preserves the original failure", async () => {
  const { page, cdp } = fakePage({
    evaluate: async () => { throw new Error("renderer crashed"); },
  });
  const diagnostics = await attachPageDiagnostics(page);
  cdp.emit("Network.requestWillBeSent", {
    requestId: "missing-response",
    request: { url: "http://127.0.0.1:5179/src/features/canvas/ProjectSelector.tsx", method: "GET" },
    type: "Script",
  });
  page.emit("pageerror", new Error("Failed to fetch dynamically imported module"));
  let caught: unknown;
  try {
    await withFailureDiagnostics(diagnostics, "owner reload", async () => {
      throw new Error("original reload failure");
    });
  } catch (error) {
    caught = error;
  }
  assert.ok(caught instanceof Error);
  assert.match(caught.message, /original reload failure/);
  assert.match(caught.message, /ProjectSelector\.tsx/);
  assert.match(caught.message, /renderer crashed/);
  assert.match(caught.message, /Failed to fetch dynamically imported module/);
  assert.equal((caught.cause as Error).message, "original reload failure");
  await diagnostics.dispose();

  let diagnosticFailure: unknown;
  try {
    await withFailureDiagnostics(
      { describe: async () => { throw new Error("diagnostics unavailable"); } },
      "owner reload",
      async () => { throw new Error("second original failure"); },
    );
  } catch (error) {
    diagnosticFailure = error;
  }
  assert.ok(diagnosticFailure instanceof Error);
  assert.match(diagnosticFailure.message, /second original failure/);
  assert.match(diagnosticFailure.message, /diagnostics failed: diagnostics unavailable/);
  assert.equal((diagnosticFailure.cause as Error).message, "second original failure");
});

test("Playwright-event fallback records pending module, HTTP 500, failures and disposes cleanly", async () => {
  const { page } = fakePage({
    cdpError: new Error("CDP is only available in Chromium"),
    evaluate: async () => ({
      viteErrorOverlay: null,
      loadingText: "Opening canvas…",
      editMode: null,
    }),
  });
  const diagnostics = await attachPageDiagnostics(page);
  const pending = fakeRequest("http://127.0.0.1:5179/src/features/canvas/Pending.tsx");
  const failedHttp = fakeRequest("http://127.0.0.1:5179/src/features/canvas/Broken.tsx");
  const failedRequest = fakeRequest("http://127.0.0.1:5179/src/features/canvas/Failed.tsx", "script", "net::ERR_FAILED");
  page.emit("request", pending);
  page.emit("request", failedHttp);
  page.emit("response", fakeResponse(failedHttp, 500));
  page.emit("requestfinished", failedHttp);
  page.emit("request", failedRequest);
  page.emit("requestfailed", failedRequest);
  page.emit("console", { type: () => "error", text: () => "Failed to load resource: 500" });
  const text = await diagnostics.describe("owner reload", { timeoutMs: 50 });
  assert.match(text, /Pending\.tsx/);
  assert.match(text, /Broken\.tsx/);
  assert.match(text, /"status": 500/);
  assert.match(text, /Failed to load resource: 500/);
  assert.match(text, /net::ERR_FAILED/);
  assert.match(text, /Opening canvas…/);
  assert.equal(diagnostics.state.failed.length, 1);
  await diagnostics.dispose();
  assert.equal(page.listenerCount(), 0);
  page.emit("request", fakeRequest("http://127.0.0.1:5179/src/after.ts"));
  assert.equal(diagnostics.state.pending.size, 1);
});

test("stalled CDP Network.enable setup falls back to Playwright events within the timeout", async () => {
  const cdp = new FakeCdp();
  cdp.send = async (method: string) => {
    cdp.sent.push(method);
    await new Promise<void>(() => {});
  };
  const { page } = fakePage({ cdp });
  const started = performance.now();
  const diagnostics = await attachPageDiagnostics(page, { cdpTimeoutMs: 25 });
  assert.ok(performance.now() - started < 1000, "attach must not hang when Network.enable never resolves");
  assert.deepEqual(cdp.sent, ["Network.enable"]);
  const pending = fakeRequest("http://127.0.0.1:5179/src/features/canvas/StalledEnable.tsx");
  page.emit("request", pending);
  const text = await diagnostics.describe("owner reload", { timeoutMs: 50 });
  assert.match(text, /StalledEnable\.tsx/);
  assert.match(text, /"status": null/);
  await diagnostics.dispose();
  assert.equal(page.listenerCount(), 0);
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.equal(cdp.detached, true);
  assert.equal(cdp.detachCalls, 1);
});

test("stalled newCDPSession setup falls back to Playwright events within the timeout", async () => {
  let sessionCalls = 0;
  const { page } = fakePage({
    newCDPSession: () => {
      sessionCalls += 1;
      return new Promise<FakeCdp>(() => {});
    },
  });
  const started = performance.now();
  const diagnostics = await attachPageDiagnostics(page, { cdpTimeoutMs: 25 });
  assert.ok(performance.now() - started < 1000, "attach must not hang when newCDPSession never resolves");
  assert.equal(sessionCalls, 1);
  page.emit("request", fakeRequest("http://127.0.0.1:5179/src/features/canvas/StalledSession.tsx"));
  const text = await diagnostics.describe("owner reload", { timeoutMs: 50 });
  assert.match(text, /StalledSession\.tsx/);
  await diagnostics.dispose();
  assert.equal(page.listenerCount(), 0);
});

test("dispose is bounded when CDP detach never resolves", async () => {
  const cdp = new FakeCdp();
  cdp.detach = async () => {
    cdp.detachCalls += 1;
    await new Promise<void>(() => {});
  };
  const { page } = fakePage({ cdp });
  const diagnostics = await attachPageDiagnostics(page, { cdpTimeoutMs: 25 });
  const started = performance.now();
  await diagnostics.dispose();
  assert.ok(performance.now() - started < 1000, "dispose must not hang when CDP detach never resolves");
  assert.equal(cdp.detachCalls, 1);
  assert.equal(cdp.listenerCount(), 0);
  assert.equal(page.listenerCount(), 0);
});
