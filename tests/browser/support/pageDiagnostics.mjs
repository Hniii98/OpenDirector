const MAX_ITEMS = 30;
export const DIAGNOSTICS_EVALUATE_TIMEOUT_MS = 1000;
export const DIAGNOSTICS_CDP_TIMEOUT_MS = 500;

function normalizeResourceType(value) {
  return typeof value === "string" ? value.toLowerCase() : "other";
}

function positiveTimeout(value, fallback) {
  return Number.isFinite(value) && value > 0 ? value : fallback;
}

function requestSummary(entry, now) {
  return {
    url: entry.url,
    method: entry.method,
    resourceType: entry.resourceType,
    status: entry.status ?? null,
    ageMs: Math.max(0, now - entry.startedAt),
  };
}

function withTimeout(promise, timeoutMs, message) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), timeoutMs);
    }),
  ]).finally(() => clearTimeout(timer));
}

export function createDiagnosticsSnapshot(state, extras = {}) {
  const now = extras.now ?? Date.now();
  const pending = [...state.pending.values()];
  const pendingModules = pending
    .filter(entry => entry.resourceType === "script")
    .map(entry => requestSummary(entry, now));
  const pendingRequests = pending
    .filter(entry => entry.resourceType !== "script")
    .map(entry => requestSummary(entry, now));
  return {
    pendingModuleCount: pendingModules.length,
    pendingModules: pendingModules.slice(0, MAX_ITEMS),
    pendingRequestCount: pendingRequests.length,
    pendingRequests: pendingRequests.slice(0, MAX_ITEMS),
    failedRequests: state.failed.slice(-MAX_ITEMS).map(entry => ({
      url: entry.url,
      resourceType: entry.resourceType,
      error: entry.error ?? null,
    })),
    httpErrors: state.httpErrors.slice(-MAX_ITEMS).map(entry => ({
      url: entry.url,
      resourceType: entry.resourceType,
      status: entry.status,
    })),
    consoleErrors: state.consoleErrors.slice(-MAX_ITEMS),
    pageErrors: state.pageErrors.slice(-MAX_ITEMS),
    viteErrorOverlay: extras.viteErrorOverlay ?? null,
    loadingText: extras.loadingText ?? null,
    editMode: extras.editMode ?? null,
    browserSnapshotError: extras.browserSnapshotError ?? null,
  };
}

export function formatDiagnostics(label, snapshot) {
  return `${label} diagnostics:\n${JSON.stringify(snapshot, null, 2)}`;
}

export async function withFailureDiagnostics(diagnostics, label, operation) {
  try {
    return await operation();
  } catch (error) {
    let details;
    try {
      details = await diagnostics.describe(label);
    } catch (diagnosticError) {
      details = `${label} diagnostics failed: ${diagnosticError?.message ?? diagnosticError}`;
    }
    const original = error instanceof Error ? error : new Error(String(error));
    throw new Error(`${original.message}\n${details}`, { cause: original });
  }
}

export async function attachPageDiagnostics(page, options = {}) {
  const cdpTimeoutMs = positiveTimeout(options.cdpTimeoutMs, DIAGNOSTICS_CDP_TIMEOUT_MS);
  const state = {
    pending: new Map(),
    failed: [],
    httpErrors: [],
    consoleErrors: [],
    pageErrors: [],
  };
  const recordHttpError = (url, resourceType, status) => {
    if (status >= 400 && state.httpErrors.length < MAX_ITEMS)
      state.httpErrors.push({ url, resourceType, status });
  };
  const onConsole = message => {
    if (message.type() === "error" && state.consoleErrors.length < MAX_ITEMS)
      state.consoleErrors.push(message.text());
  };
  const onPageError = error => {
    if (state.pageErrors.length < MAX_ITEMS)
      state.pageErrors.push(String(error?.message ?? error));
  };
  page.on("console", onConsole);
  page.on("pageerror", onPageError);

  let cdp = null;
  const cdpListeners = [];
  const playwrightStarted = new WeakMap();
  const pageListeners = [];
  const listenCdp = (session, event, handler) => {
    session.on(event, handler);
    cdpListeners.push([event, handler]);
  };
  const removeCdpListeners = session => {
    if (!session) return;
    for (const [event, handler] of cdpListeners) {
      if (typeof session.off === "function") session.off(event, handler);
      else if (typeof session.removeListener === "function") session.removeListener(event, handler);
    }
    cdpListeners.length = 0;
  };
  const detachCdpSession = session => withTimeout(
    Promise.resolve().then(() => session.detach()),
    cdpTimeoutMs,
    `CDP detach timed out after ${cdpTimeoutMs}ms`,
  ).catch(() => {});
  const newSessionPromise = Promise.resolve().then(() => page.context().newCDPSession(page));
  let createdSession = null;
  try {
    createdSession = await withTimeout(
      newSessionPromise,
      cdpTimeoutMs,
      `CDP session setup timed out after ${cdpTimeoutMs}ms`,
    );
    cdp = createdSession;
    await withTimeout(
      Promise.resolve().then(() => cdp.send("Network.enable")),
      cdpTimeoutMs,
      `CDP Network.enable timed out after ${cdpTimeoutMs}ms`,
    );
    listenCdp(cdp, "Network.requestWillBeSent", event => {
      state.pending.set(event.requestId, {
        url: event.request.url,
        method: event.request.method,
        resourceType: normalizeResourceType(event.type),
        startedAt: Date.now(),
        status: null,
      });
    });
    listenCdp(cdp, "Network.responseReceived", event => {
      const entry = state.pending.get(event.requestId);
      if (!entry) return;
      entry.status = event.response.status;
      recordHttpError(entry.url, entry.resourceType, entry.status);
    });
    listenCdp(cdp, "Network.loadingFinished", event => {
      state.pending.delete(event.requestId);
    });
    listenCdp(cdp, "Network.loadingFailed", event => {
      const entry = state.pending.get(event.requestId);
      state.pending.delete(event.requestId);
      if (!entry || event.canceled) return;
      if (state.failed.length < MAX_ITEMS)
        state.failed.push({
          url: entry.url,
          resourceType: entry.resourceType,
          error: event.errorText ?? "failed",
        });
    });
  } catch {
    if (createdSession) {
      const session = createdSession;
      cdp = null;
      removeCdpListeners(session);
      void detachCdpSession(session);
    } else {
      newSessionPromise.then(
        lateSession => {
          if (lateSession) void detachCdpSession(lateSession);
        },
        () => {},
      );
    }
    cdp = null;
    cdpListeners.length = 0;
  }

  if (!cdp) {
    const listen = (event, handler) => {
      page.on(event, handler);
      pageListeners.push([event, handler]);
    };
    listen("request", request => {
      const entry = {
        url: request.url(),
        method: request.method(),
        resourceType: normalizeResourceType(request.resourceType()),
        startedAt: Date.now(),
        status: null,
      };
      playwrightStarted.set(request, entry);
      state.pending.set(request, entry);
    });
    listen("response", response => {
      const request = response.request();
      const entry = playwrightStarted.get(request);
      if (!entry) return;
      entry.status = response.status();
      recordHttpError(entry.url, entry.resourceType, entry.status);
    });
    listen("requestfinished", request => {
      if (!playwrightStarted.has(request)) return;
      playwrightStarted.delete(request);
      state.pending.delete(request);
    });
    listen("requestfailed", request => {
      const entry = playwrightStarted.get(request);
      playwrightStarted.delete(request);
      state.pending.delete(request);
      if (!entry) return;
      const failure = request.failure()?.errorText ?? "failed";
      if (failure === "net::ERR_ABORTED") return;
      if (state.failed.length < MAX_ITEMS)
        state.failed.push({ url: entry.url, resourceType: entry.resourceType, error: failure });
    });
  }

  const detachCdp = async () => {
    const session = cdp;
    cdp = null;
    if (!session) return;
    removeCdpListeners(session);
    await detachCdpSession(session);
  };

  return {
    state,
    async describe(label = "page", options = {}) {
      const timeoutMs = Number.isFinite(options.timeoutMs) && options.timeoutMs > 0
        ? options.timeoutMs
        : DIAGNOSTICS_EVALUATE_TIMEOUT_MS;
      const nodeSnapshot = createDiagnosticsSnapshot(state, { now: Date.now() });
      let browserState = { browserSnapshotError: null };
      try {
        const result = await withTimeout(
          Promise.resolve().then(() => page.evaluate(() => {
            const overlay = document.querySelector("vite-error-overlay");
            return {
              viteErrorOverlay: (overlay?.shadowRoot?.textContent ?? overlay?.textContent ?? "").trim().slice(0, 2000) || null,
              loadingText: document.querySelector(".canvas-loading-screen")?.textContent?.trim() ?? null,
              editMode: document.querySelector("[data-edit-mode]")?.getAttribute("data-edit-mode") ?? null,
            };
          })),
          timeoutMs,
          `page diagnostics snapshot timed out after ${timeoutMs}ms`,
        );
        browserState = {
          viteErrorOverlay: result?.viteErrorOverlay ?? null,
          loadingText: result?.loadingText ?? null,
          editMode: result?.editMode ?? null,
          browserSnapshotError: null,
        };
      } catch (error) {
        browserState = { browserSnapshotError: String(error?.message ?? error) };
      }
      return formatDiagnostics(label, { ...nodeSnapshot, ...browserState });
    },
    async dispose() {
      page.off("console", onConsole);
      page.off("pageerror", onPageError);
      for (const [event, handler] of pageListeners) page.off(event, handler);
      pageListeners.length = 0;
      await detachCdp();
    },
  };
}
