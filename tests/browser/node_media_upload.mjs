import assert from "node:assert/strict";
import { launchBrowser } from "./engine.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const headers = { "X-OpenDirector-Request": "1" };
const health = await fetch(`${base}/api/creation-test-health`, { headers });
assert.ok(health.ok && (await health.json()).isolated, "Requires an isolated creation API");

const picture = {
  name: "replace-probe.png",
  mimeType: "image/png",
  buffer: Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAAQUlEQVR42u3OMQEAAAgDoJnc6BpjDyQgdWXm5wEECBAgQIAAAQIECBAgQIAAAQIECBAgQIAAAQIECBAgQIAAgW8LPAABAV/9nQ0AAAAASUVORK5CYII=",
    "base64",
  ),
};

const replacement = {
  name: "replace-probe-2.png",
  mimeType: "image/png",
  buffer: Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAACXBIWXMAAAABAAAAAQBPJcTWAAAAb0lEQVR4nO3PAQkAAAyEwO8feiyGCMIF0G0nxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzQgxxc0IMcXNCDHFzSg9sFe4OIMD8UiAAAAAElFTkSuQmCC",
    "base64",
  ),
};

const browser = await launchBrowser();
try {
  const page = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 900 } });
  await page.addInitScript(() => {
    try { localStorage.setItem("opendirector.modelSetup.v1", "dismissed"); } catch {}
  });
  page.setDefaultTimeout(20000);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));

  const seed = await browser.newPage({ locale: "en-US" });
  await seed.route((url) => url.pathname === "/", (route) =>
    route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }));
  await seed.goto(`${base}/`);
  const project = await seed.evaluate(async () => {
    const { createDocument, createNode } = await import("/src/features/providers/model.ts");
    const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const document = createDocument(`Media replace ${crypto.randomUUID().slice(0, 8)}`);
    const node = createNode("image", { x: 120, y: 120 }, { title: "Empty image" });
    document.nodes = [node];
    const saved = await importWorkspaceDocument(document);
    await releaseBackendProject();
    return { id: saved.id, title: saved.title, node: node.id };
  });
  await seed.close();
  const nodeId = project.node;

  await page.goto(`${base}/ai-tool/ai-canvas/${project.id}`);
  await page.waitForFunction(() => {
    const workspace = document.querySelector(".cw-workspace");
    return workspace?.getAttribute("aria-busy") === "false" && !workspace.inert;
  });

  const node = page.locator(`.react-flow__node[data-id="${nodeId}"]`);
  await node.waitFor();
  await node.hover();
  const uploads = [];
  page.on("request", (request) => {
    if (request.method() === "PUT" && request.url().includes("/uploads/")) uploads.push(request.url());
  });
  let acknowledge;
  const reloaded = new Promise((resolve) => { acknowledge = resolve; });
  const commands = `**/api/creation/projects/${project.id}/commands`;
  await page.route(commands, async (route) => {
    const response = await route.fetch();
    const state = await (await fetch(`${base}/api/creation/projects/${project.id}`, { headers })).json();
    if (state.canvasItems.find((entry) => entry.id === nodeId)?.binding?.role === "material") await reloaded;
    await route.fulfill({ response }).catch(() => {});
  });
  const chooser = page.waitForEvent("filechooser");
  await node.getByRole("button", { name: /Upload image/i }).click();
  await (await chooser).setFiles(picture);
  let item = null;
  for (let attempt = 0; attempt < 120; attempt += 1) {
    const response = await fetch(`${base}/api/creation/projects/${project.id}`, { headers });
    const state = await response.json();
    item = state.canvasItems.find((entry) => entry.id === nodeId);
    if (item?.binding?.role === "material" && item?.binding?.objectRef?.assetId) break;
    await page.waitForTimeout(100);
  }
  assert.equal(uploads.length, 1, "replacing node media must upload its bytes exactly once, not keep a page-local preview");

  const snapshot = await (await fetch(`${base}/api/creation/projects/${project.id}`, { headers })).json();
  item = snapshot.canvasItems.find((entry) => entry.id === nodeId);
  assert.equal(item.binding.role, "material");
  const assetId = item.binding.objectRef.assetId;
  const asset = snapshot.assets.find((entry) => entry.id === assetId);
  assert.ok(asset, "the replaced media must be registered as an asset");
  assert.equal(asset.name, picture.name);

  const loading = new Set();
  page.on("request", (request) => loading.add(request));
  for (const event of ["requestfinished", "requestfailed"]) page.on(event, (request) => loading.delete(request));
  await page.reload({ waitUntil: "commit" });
  acknowledge();
  await page.waitForFunction(() => {
    const workspace = document.querySelector(".cw-workspace");
    return workspace?.getAttribute("aria-busy") === "false" && !workspace.inert;
  }).catch(async (error) => {
    console.error("reload did not finish:", await page.locator("body").innerText(), errors,
      [...loading].map((request) => `${request.method()} ${request.url()}`));
    throw error;
  });
  await page.unroute(commands);
  await page.waitForFunction((id) => {
    const image = document.querySelector(`.react-flow__node[data-id="${id}"] img`);
    return Boolean(image && image.complete && image.naturalWidth > 0);
  }, nodeId, { timeout: 20000 });
  assert.equal(await node.locator(".cw-placeholder-upload").count(), 0);
  assert.equal(await page.locator("dialog.cw-conflicts").count(), 0,
    "reloading before the save is acknowledged must not report a conflict with the same asset");
  const recovered = await (await fetch(`${base}/api/creation/projects/${project.id}`, { headers })).json();
  assert.equal(recovered.canvasItems.find((entry) => entry.id === nodeId).binding.objectRef.assetId, assetId);
  assert.equal(recovered.assets.length, snapshot.assets.length);
  assert.equal(uploads.length, 1, "reloading must not upload the same bytes again");
  assert.deepEqual(errors, []);

  await node.click({ button: "right" });
  const secondChooser = page.waitForEvent("filechooser");
  await page.getByRole("menuitem", { name: "Replace asset" }).click();
  await (await secondChooser).setFiles(replacement);
  let replaced = null;
  for (let attempt = 0; attempt < 120; attempt += 1) {
    const response = await fetch(`${base}/api/creation/projects/${project.id}`, { headers });
    const state = await response.json();
    const current = state.canvasItems.find((entry) => entry.id === nodeId);
    if (
      current?.binding?.role === "material" &&
      current.binding.objectRef?.assetId &&
      current.binding.objectRef.assetId !== assetId
    ) {
      replaced = state;
      break;
    }
    await page.waitForTimeout(100);
  }
  assert.ok(replaced, "replacing a registered asset must bind a new asset");
  assert.equal(uploads.length, 2, "each replacement uploads its bytes exactly once");
  const replacedItem = replaced.canvasItems.find((entry) => entry.id === nodeId);
  const replacedAsset = replaced.assets.find((entry) => entry.id === replacedItem.binding.objectRef.assetId);
  assert.equal(replacedAsset.name, replacement.name);

  await page.reload();
  await page.waitForFunction(() => {
    const workspace = document.querySelector(".cw-workspace");
    return workspace?.getAttribute("aria-busy") === "false" && !workspace.inert;
  });
  await page.waitForFunction((id) => {
    const image = document.querySelector(`.react-flow__node[data-id="${id}"] img`);
    return Boolean(image && image.complete && image.naturalWidth > 0);
  }, nodeId, { timeout: 20000 });
  const persisted = await (await fetch(`${base}/api/creation/projects/${project.id}`, { headers })).json();
  assert.equal(
    persisted.canvasItems.find((entry) => entry.id === nodeId).binding.objectRef.assetId,
    replacedItem.binding.objectRef.assetId,
  );
  assert.deepEqual(errors, []);

  const failing = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 900 } });
  await failing.addInitScript(() => {
    try { localStorage.setItem("opendirector.modelSetup.v1", "dismissed"); } catch {}
  });
  failing.setDefaultTimeout(20000);
  const seedFailure = await browser.newPage({ locale: "en-US" });
  await seedFailure.route((url) => url.pathname === "/", (route) =>
    route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }));
  await seedFailure.goto(`${base}/`);
  const failureProject = await seedFailure.evaluate(async () => {
    const { createDocument, createNode } = await import("/src/features/providers/model.ts");
    const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const document = createDocument(`Media failure ${crypto.randomUUID().slice(0, 8)}`);
    const node = createNode("image", { x: 120, y: 120 }, { title: "Empty image" });
    document.nodes = [node];
    const saved = await importWorkspaceDocument(document);
    await releaseBackendProject();
    return { id: saved.id, title: saved.title, node: node.id };
  });
  await seedFailure.close();
  await failing.goto(`${base}/ai-tool/ai-canvas/${failureProject.id}`);
  await failing.waitForFunction(() => {
    const workspace = document.querySelector(".cw-workspace");
    return workspace?.getAttribute("aria-busy") === "false" && !workspace.inert;
  });
  const failingNode = failing.locator(`.react-flow__node[data-id="${failureProject.node}"]`);
  await failingNode.waitFor();
  await failingNode.hover();
  await failing.route("**/uploads/**", (route) =>
    route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "fixture upload failure" }) }));
  const failingChooser = failing.waitForEvent("filechooser");
  await failingNode.getByRole("button", { name: /Upload image/i }).click();
  await (await failingChooser).setFiles(picture);
  await failing.locator(".cw-toast [role=status], .cw-toast [role=alert]")
    .filter({ hasText: "fixture upload failure" }).waitFor();
  const failedSnapshot = await (await fetch(`${base}/api/creation/projects/${failureProject.id}`, { headers })).json();
  const failedItem = failedSnapshot.canvasItems.find((entry) => entry.id === failureProject.node);
  assert.ok(!failedItem.binding?.objectRef?.assetId, "a failed upload must not bind an asset");
  await failing.close();

  const linkedSeed = await browser.newPage({ locale: "en-US" });
  await linkedSeed.route((url) => url.pathname === "/", (route) =>
    route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }));
  await linkedSeed.goto(`${base}/`);
  const linkedProject = await linkedSeed.evaluate(async ({ picA, picB }) => {
    const { createDocument, createNode } = await import("/src/features/providers/model.ts");
    const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
    const { creationClient } = await import("/src/backend/creationClient.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const toBlob = (b64) => {
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      return new Blob([bytes], { type: "image/png" });
    };
    const document = createDocument(`Linked replace fence ${crypto.randomUUID().slice(0, 8)}`);
    const node = createNode("image", { x: 120, y: 120 }, { title: "Original image" });
    document.nodes = [node];
    const saved = await importWorkspaceDocument(document);
    const client = creationClient(saved.id);
    const initial = await client.importBlob(toBlob(picA), "initial.png", "image");
    const { workspaceProjection } = await import("/src/backend/workspace.ts");
    const initialRes = await workspaceProjection(saved.id).resource(initial);
    const { saveWorkspaceDocument } = await import("/src/backend/workspace.ts");
    await saveWorkspaceDocument({
      ...saved,
      nodes: saved.nodes.map((n) => n.id === node.id ? {
        ...n,
        data: { ...n.data, src: initialRes.src, backendAssetId: initial.assetId, width: initialRes.width, height: initialRes.height },
      } : n),
    });
    const a = (await client.importBlob(toBlob(picA), "linked-a.png", "image")).assetId;
    const b = (await client.importBlob(toBlob(picB), "linked-b.png", "image")).assetId;
    const c = (await client.importBlob(toBlob(picA), "linked-c.png", "image")).assetId;
    const d = (await client.importBlob(toBlob(picB), "linked-d.png", "image")).assetId;
    await releaseBackendProject();
    return { id: saved.id, title: saved.title, node: node.id, assets: { a, b, c, d } };
  }, { picA: picture.buffer.toString("base64"), picB: replacement.buffer.toString("base64") });
  await linkedSeed.close();

  const seedAssetA = linkedProject.assets.a;
  const seedAssetB = linkedProject.assets.b;
  const seedAssetC = linkedProject.assets.c;
  const seedAssetD = linkedProject.assets.d;

  const linkedPage = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 900 } });
  const linkedErrors = [];
  linkedPage.on("pageerror", (error) => linkedErrors.push(error.message));
  await linkedPage.addInitScript(() => {
    try { localStorage.setItem("opendirector.modelSetup.v1", "dismissed"); } catch {}
    const state = {
      queue: [],
      tasks: [],
      delayedTasks: [],
      cancelled: [],
      failDeletesById: {},
      deleteAttemptsById: {},
      links: [],
      selectCalls: 0,
      lostReply: null,
      pollCount: 0,
      pickerOpen: false,
      deferPicker: false,
      resolvePendingPicker: null,
      pendingPickers: [],
      deferNextPicker() {
        state.deferPicker = true;
      },
      resolvePickerAt(index, task) {
        const resolve = state.pendingPickers[index];
        state.pendingPickers[index] = null;
        if (state.resolvePendingPicker === resolve) state.resolvePendingPicker = null;
        state.pickerOpen = state.pendingPickers.some(Boolean);
        if (resolve) resolve(task);
      },
      resolvePicker(task) {
        const resolve = state.resolvePendingPicker;
        const index = state.pendingPickers.indexOf(resolve);
        if (index >= 0) state.pendingPickers[index] = null;
        state.resolvePendingPicker = null;
        state.pickerOpen = state.pendingPickers.some(Boolean);
        if (resolve) resolve(task);
      },
    };
    window.__linkedHarness = state;
    window.__seenToasts = [];
    const seen = new Set();
    const record = () => {
      for (const el of document.querySelectorAll(".cw-toast [role=alert], .cw-toast [role=status]")) {
        const text = (el.textContent || "").trim();
        if (text && !seen.has(text)) {
          seen.add(text);
          window.__seenToasts.push(text);
        }
      }
    };
    window.addEventListener("DOMContentLoaded", () => {
      new MutationObserver(record).observe(document.documentElement, { childList: true, subtree: true, characterData: true });
      record();
    });
    window.opendirectorDesktop = {
      registerSession: () => {},
      setLocale: () => {},
      setExporting: () => {},
      selectLinkedMedia: async (input) => {
        state.selectCalls += 1;
        if (state.lostReply) {
          const lost = state.lostReply;
          state.lostReply = null;
          if (lost.serverTask) {
            const created = { ...lost.serverTask, selectionId: input?.selectionId };
            if (lost.delayGets) state.delayedTasks.push({ task: created, remainingGets: lost.delayGets });
            else state.tasks.push(created);
          }
          return { errorCode: lost.errorCode ?? "storage_unavailable" };
        }
        if (state.deferPicker) {
          state.deferPicker = false;
          state.pickerOpen = true;
          const next = await new Promise((resolve) => {
            state.resolvePendingPicker = resolve;
            state.pendingPickers.push(resolve);
          });
          if (!next) return { tasks: [] };
          if (next.__lostReply) {
            const created = { ...next.serverTask, selectionId: input?.selectionId };
            if (next.delayGets) state.delayedTasks.push({ task: created, remainingGets: next.delayGets });
            else state.tasks.push(created);
            return { errorCode: next.errorCode ?? "storage_unavailable" };
          }
          const created = { ...next, selectionId: input?.selectionId };
          state.tasks.push(created);
          return { tasks: [{ ...created }] };
        }
        const next = state.queue.shift();
        if (!next) return { tasks: [] };
        const created = { ...next, selectionId: input?.selectionId };
        state.tasks.push(created);
        return { tasks: [{ ...created }] };
      },
      dropLinkedMedia: async (input) => {
        const next = state.queue.shift();
        if (!next) return { tasks: [] };
        const created = { ...next, selectionId: input?.selectionId };
        state.tasks.push(created);
        return { tasks: [{ ...created }] };
      },
    };
  });
  linkedPage.setDefaultTimeout(20000);
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/linked-media`, async (route) => {
    const links = await linkedPage.evaluate(() => window.__linkedHarness.links);
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(links) });
  });
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/linked-imports**`, async (route) => {
    const url = new URL(route.request().url());
    const method = route.request().method();
    if (method === "DELETE") {
      const id = url.pathname.split("/").pop();
      const result = await linkedPage.evaluate((importId) => {
        const harness = window.__linkedHarness;
        harness.deleteAttemptsById[importId] = (harness.deleteAttemptsById[importId] ?? 0) + 1;
        const failLeft = harness.failDeletesById[importId] ?? 0;
        if (failLeft > 0) {
          harness.failDeletesById[importId] = failLeft - 1;
          return { transientError: true };
        }
        const task = harness.tasks.find((item) => item.importId === importId);
        if (task?.status === "failed") return { closed: true };
        harness.cancelled.push(importId);
        if (task) task.status = "cancelled";
        return {
          closed: false,
          task: task ?? { importId, assetId: "", name: "", kind: "image", bytesRead: 0, preview: false, retryable: false, status: "cancelled" },
        };
      }, id);
      if (result.transientError) {
        await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "transient_delete_error", code: "storage_unavailable" }) });
        return;
      }
      if (result.closed) {
        await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "import_closed" }) });
        return;
      }
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(result.task) });
      return;
    }
    if (method === "POST" && url.pathname.endsWith("/retry")) {
      const id = url.pathname.split("/").at(-2);
      const updated = await linkedPage.evaluate((importId) => {
        const task = window.__linkedHarness.tasks.find((item) => item.importId === importId);
        if (task) {
          task.status = "preparing";
          task.errorCode = undefined;
          task.retryable = false;
        }
        return task;
      }, id);
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(updated) });
      return;
    }
    if (method === "GET") {
      const failOnce = await linkedPage.evaluate(() => {
        if (window.__linkedHarness.failNextImportList) {
          window.__linkedHarness.failNextImportList -= 1;
          return true;
        }
        return false;
      });
      if (failOnce) {
        await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "temporary" }) });
        return;
      }
      const tasks = await linkedPage.evaluate(() => {
        const harness = window.__linkedHarness;
        harness.pollCount += 1;
        if (harness.delayedTasks.length) {
          const remaining = [];
          for (const entry of harness.delayedTasks) {
            entry.remainingGets -= 1;
            if (entry.remainingGets <= 0) harness.tasks.push(entry.task);
            else remaining.push(entry);
          }
          harness.delayedTasks = remaining;
        }
        return harness.tasks;
      });
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(tasks) });
      return;
    }
    await route.continue();
  });

  await linkedPage.goto(`${base}/ai-tool/ai-canvas/${linkedProject.id}`);
  await linkedPage.waitForFunction(() => {
    const workspace = document.querySelector(".cw-workspace");
    return workspace?.getAttribute("aria-busy") === "false" && !workspace.inert;
  });

  const targetNode = linkedPage.locator(`.react-flow__node[data-id="${linkedProject.node}"]`);
  await targetNode.waitFor();

  const triggerReplaceWith = async (task) => {
    await linkedPage.evaluate((nextTask) => window.__linkedHarness.queue.push(nextTask), task);
    await targetNode.click({ button: "right" });
    await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
    await linkedPage.waitForFunction(
      (id) => window.__linkedHarness.tasks.some((item) => item.importId === id),
      task.importId,
    );
  };
  const completeTask = async (importId) => {
    await linkedPage.evaluate((id) => {
      const task = window.__linkedHarness.tasks.find((item) => item.importId === id);
      if (task) task.status = "completed";
    }, importId);
  };
  const waitForBoundAsset = async (expectedAssetId, previousSrc) => {
    let matched = false;
    let lastItem = null;
    for (let attempt = 0; attempt < 80; attempt += 1) {
      const snap = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
      const item = snap.canvasItems.find((entry) => entry.id === linkedProject.node);
      lastItem = item?.binding ?? null;
      if (item?.binding?.role === "material" && item.binding.objectRef?.assetId === expectedAssetId) {
        matched = true;
        break;
      }
      await linkedPage.waitForTimeout(100);
    }
    if (!matched) {
      const toasts = await linkedPage.locator(".cw-toast").allTextContents();
      const seenToasts = await linkedPage.evaluate(() => window.__seenToasts);
      const tasks = await linkedPage.evaluate(() => window.__linkedHarness.tasks);
      assert.fail(`expected node ${linkedProject.node} to bind asset ${expectedAssetId}; got ${JSON.stringify(lastItem)}; toasts=${JSON.stringify(toasts)}; seenToasts=${JSON.stringify(seenToasts)}; errors=${JSON.stringify(linkedErrors)}; tasks=${JSON.stringify(tasks)}`);
    }
    if (previousSrc !== undefined) {
      await linkedPage.waitForFunction(({ id, prev }) => {
        const img = document.querySelector(`.react-flow__node[data-id="${id}"] img`);
        return Boolean(img && img.complete && img.naturalWidth > 0 && img.getAttribute("src") !== prev);
      }, { id: linkedProject.node, prev: previousSrc }, { timeout: 20000 });
    }
  };

  await triggerReplaceWith({
    importId: "imp-a1", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await triggerReplaceWith({
    importId: "imp-b1", assetId: seedAssetB, name: "linked-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-a1"));
  await completeTask("imp-a1");
  await linkedPage.waitForTimeout(700);
  const midSnap1 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  const midItem1 = midSnap1.canvasItems.find((entry) => entry.id === linkedProject.node);
  assert.notEqual(midItem1?.binding?.objectRef?.assetId, seedAssetA, "superseded task A must not replace node when completing first");
  assert.ok(midSnap1.assets.some((asset) => asset.id === seedAssetA), "reconciled superseded asset A must remain registered");
  const prevSrc1 = await targetNode.locator("img").getAttribute("src");
  await completeTask("imp-b1");
  await waitForBoundAsset(seedAssetB, prevSrc1);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts1 = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts1.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts1.join("; ")}`);

  await triggerReplaceWith({
    importId: "imp-a2", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await triggerReplaceWith({
    importId: "imp-b2", assetId: seedAssetC, name: "linked-c.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-a2"));
  const prevSrc2 = await targetNode.locator("img").getAttribute("src");
  await completeTask("imp-b2");
  await waitForBoundAsset(seedAssetC, prevSrc2);
  await completeTask("imp-a2");
  await linkedPage.waitForTimeout(700);
  const midSnap2 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  const midItem2 = midSnap2.canvasItems.find((entry) => entry.id === linkedProject.node);
  assert.equal(midItem2?.binding?.objectRef?.assetId, seedAssetC, "late superseded task A must not revert node replaced by B");
  assert.ok(midSnap2.assets.some((asset) => asset.id === seedAssetA), "reconciled superseded asset A must remain registered");
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts2 = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts2.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts2.join("; ")}`);

  await triggerReplaceWith({
    importId: "imp-a3", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pickerOpen === true);
  await completeTask("imp-a3");
  await linkedPage.waitForTimeout(700);
  const heldSnap1 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  const heldItem1 = heldSnap1.canvasItems.find((entry) => entry.id === linkedProject.node);
  assert.equal(heldItem1?.binding?.objectRef?.assetId, seedAssetC, "completed task A must wait while newer picker B is open");
  const prevSrc3 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate((task) => window.__linkedHarness.resolvePicker(task), {
    importId: "imp-b3", assetId: seedAssetD, name: "linked-d.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-a3"));
  await completeTask("imp-b3");
  await waitForBoundAsset(seedAssetD, prevSrc3);
  const afterConfirmSnap = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.ok(afterConfirmSnap.assets.some((asset) => asset.id === seedAssetA));
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts3 = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts3.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts3.join("; ")}`);

  await triggerReplaceWith({
    importId: "imp-a4", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pickerOpen === true);
  await completeTask("imp-a4");
  await linkedPage.waitForTimeout(700);
  const heldSnap2 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  const heldItem2 = heldSnap2.canvasItems.find((entry) => entry.id === linkedProject.node);
  assert.equal(heldItem2?.binding?.objectRef?.assetId, seedAssetD, "completed task A must wait while newer picker B is open");
  const prevSrc4 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate(() => window.__linkedHarness.resolvePicker(null));
  await waitForBoundAsset(seedAssetA, prevSrc4);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts4 = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts4.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts4.join("; ")}`);

  const armResourceHold = async (projectId) => {
    await linkedPage.evaluate(async (id) => {
      const { workspaceProjection } = await import("/src/backend/workspace.ts");
      const proj = workspaceProjection(id);
      const original = proj.resource.bind(proj);
      let release;
      const gate = new Promise((resolve) => { release = resolve; });
      window.__holdResource = { entered: false, release };
      proj.resource = async (...args) => {
        window.__holdResource.entered = true;
        await gate;
        proj.resource = original;
        return original(...args);
      };
    }, projectId);
  };

  await triggerReplaceWith({
    importId: "imp-a5", assetId: seedAssetB, name: "linked-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await armResourceHold(linkedProject.id);
  await completeTask("imp-a5");
  await linkedPage.waitForFunction(() => window.__holdResource?.entered === true);
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pickerOpen === true);
  await linkedPage.evaluate(() => window.__holdResource.release());
  await linkedPage.waitForTimeout(700);
  const heldInflight1 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(
    heldInflight1.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId,
    seedAssetA,
    "in-flight resource read must wait while newer picker B is open",
  );
  const prevSrc5 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate((task) => window.__linkedHarness.resolvePicker(task), {
    importId: "imp-b5", assetId: seedAssetC, name: "linked-c.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-a5"));
  await completeTask("imp-b5");
  await waitForBoundAsset(seedAssetC, prevSrc5);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);

  await triggerReplaceWith({
    importId: "imp-a6", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await armResourceHold(linkedProject.id);
  await completeTask("imp-a6");
  await linkedPage.waitForFunction(() => window.__holdResource?.entered === true);
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pickerOpen === true);
  await linkedPage.evaluate(() => window.__holdResource.release());
  await linkedPage.waitForTimeout(700);
  const heldInflight2 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(
    heldInflight2.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId,
    seedAssetC,
    "in-flight resource read must wait while newer picker B is open",
  );
  const prevSrc6 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate(() => window.__linkedHarness.resolvePicker(null));
  await waitForBoundAsset(seedAssetA, prevSrc6);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);

  let holdState = { armed: false, dispatched: false, release: null };
  const holdCommandsRoute = async (route) => {
    if (route.request().method() === "POST" && holdState.armed) {
      holdState.armed = false;
      holdState.dispatched = true;
      await new Promise((resolve) => { holdState.release = resolve; });
      await route.continue();
      return;
    }
    await route.continue();
  };
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/commands`, holdCommandsRoute);

  const prevSrcA7 = await targetNode.locator("img").getAttribute("src");
  holdState = { armed: true, dispatched: false, release: null };
  await triggerReplaceWith({
    importId: "imp-a7", assetId: seedAssetB, name: "linked-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-a7");
  const deadline7a = Date.now() + 20000;
  while (!holdState.dispatched && Date.now() < deadline7a) await linkedPage.waitForTimeout(50);
  assert.equal(holdState.dispatched, true, "expected imp-a7 command POST to dispatch");
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pickerOpen === true);
  holdState.release?.();
  await waitForBoundAsset(seedAssetB, prevSrcA7);
  const prevSrcB7 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate((task) => window.__linkedHarness.resolvePicker(task), {
    importId: "imp-b7", assetId: seedAssetD, name: "linked-d.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-b7");
  await waitForBoundAsset(seedAssetD, prevSrcB7);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts7a = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts7a.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts7a.join("; ")}`);

  const prevSrcA8 = await targetNode.locator("img").getAttribute("src");
  holdState = { armed: true, dispatched: false, release: null };
  await triggerReplaceWith({
    importId: "imp-a8", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-a8");
  const deadline7b = Date.now() + 20000;
  while (!holdState.dispatched && Date.now() < deadline7b) await linkedPage.waitForTimeout(50);
  assert.equal(holdState.dispatched, true, "expected imp-a8 command POST to dispatch");
  await triggerReplaceWith({
    importId: "imp-b8", assetId: seedAssetC, name: "linked-c.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-b8");
  await linkedPage.waitForTimeout(300);
  holdState.release?.();
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/commands`, holdCommandsRoute);
  await waitForBoundAsset(seedAssetC, prevSrcA8);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts7b = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts7b.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts7b.join("; ")}`);

  const switchProject = async (name) => {
    await linkedPage.getByRole("button", { name: "Switch project", exact: true }).click();
    await linkedPage.getByRole("menuitemradio", { name, exact: true }).click();
    await linkedPage
      .locator('[data-testid="canvas-workspace"][aria-busy="false"] .cw-project-heading')
      .getByText(name, { exact: true })
      .waitFor();
  };

  await linkedPage.evaluate(() => {
    window.__linkedHarness.pendingPickers = [];
  });
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pendingPickers.length === 1);
  await switchProject(project.title);
  await switchProject(linkedProject.title);
  await targetNode.waitFor();
  await triggerReplaceWith({
    importId: "imp-a9", assetId: seedAssetA, name: "linked-a.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate(() => window.__linkedHarness.deferNextPicker());
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pendingPickers.length === 2);
  await linkedPage.evaluate(() => window.__linkedHarness.resolvePickerAt(0, null));
  await linkedPage.waitForTimeout(150);
  await completeTask("imp-a9");
  await linkedPage.waitForTimeout(700);
  const switchHeldSnap = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(
    switchHeldSnap.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId,
    seedAssetC,
    "stale picker from before A->B->A switch must not release the reopened slot gate",
  );
  const prevSrc9 = await targetNode.locator("img").getAttribute("src");
  await linkedPage.evaluate((task) => window.__linkedHarness.resolvePickerAt(1, task), {
    importId: "imp-b9", assetId: seedAssetD, name: "linked-d.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-b9");
  await waitForBoundAsset(seedAssetD, prevSrc9);
  assert.equal(await linkedPage.locator(".cw-toast [role=alert]").count(), 0);
  const toasts9 = await linkedPage.locator(".cw-toast [role=status]").allTextContents();
  assert.equal(toasts9.some((text) => /could not be placed|changed|failed/i.test(text)), false, `unexpected toast: ${toasts9.join("; ")}`);

  let rejectOnce = true;
  const rejectCommandsRoute = async (route) => {
    if (route.request().method() === "POST" && rejectOnce) {
      rejectOnce = false;
      const body = JSON.parse(route.request().postData() || "{}");
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          commandId: body.commandId ?? "",
          projectId: linkedProject.id,
          inputFingerprint: "",
          status: "rejected",
          changed: [],
          jobIds: [],
          issues: [
            {
              code: "revision_conflict",
              message: "Simulated save conflict",
              objectId: linkedProject.node,
              field: null,
            },
          ],
          eventCursor: 1,
        }),
      });
      return;
    }
    await route.continue();
  };
  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.links = [{
      assetId,
      commandId: crypto.randomUUID(),
      bindingVersion: 1,
      status: "online",
    }];
  }, seedAssetB);
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/commands`, rejectCommandsRoute);
  await triggerReplaceWith({
    importId: "imp-fail-1", assetId: seedAssetB, name: "linked-fail.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-fail-1");
  await linkedPage.locator(".cw-toast [role=status], .cw-toast [role=alert]")
    .filter({ hasText: /placement|conflict|could not be placed|failed|not saved|changed/i })
    .first()
    .waitFor();
  const failedRowText = await linkedPage.locator(".cw-linked").textContent();
  assert.equal(/linked-fail\.png[\s\S]{0,80}(Verifying|Preparing|Registering)/i.test(failedRowText || ""), false);
  assert.equal(/linked-fail\.png[\s\S]{0,120}Could not access this media/i.test(failedRowText || ""), false);
  assert.equal(/linked-fail\.png[\s\S]{0,120}Could not apply to the canvas/i.test(failedRowText || ""), true);
  await linkedPage.locator(".cw-linked").getByRole("button", { name: "Add to canvas" }).waitFor();
  await linkedPage.locator(".cw-linked").getByRole("button", { name: "Relink file" }).waitFor();
  await linkedPage.locator(".cw-linked").getByRole("button", { name: "Copy into project" }).waitFor();
  const pollsAfterFail = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  await linkedPage.waitForTimeout(1200);
  const pollsLater = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  assert.equal(pollsLater, pollsAfterFail, "polling must stop after a rejected placement settles the task as failed");
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/commands`, rejectCommandsRoute);

  const prevSrcInlineRetry = await targetNode.locator("img").getAttribute("src");
  const selectCallsBeforeInlineRetry = await linkedPage.evaluate(() => window.__linkedHarness.selectCalls);
  await linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-fail.png" }).getByRole("button", { name: "Retry" }).click();
  await waitForBoundAsset(seedAssetB, prevSrcInlineRetry);
  const selectCallsAfterInlineRetry = await linkedPage.evaluate(() => window.__linkedHarness.selectCalls);
  assert.equal(selectCallsAfterInlineRetry, selectCallsBeforeInlineRetry, "retrying placement must reuse the already-registered asset without reopening the picker");
  const afterInlineRetryText = await linkedPage.locator(".cw-linked").textContent();
  assert.equal(/linked-fail\.png/i.test(afterInlineRetryText || ""), false, "placement-failure row must clear after explicit placement retry succeeds");

  let rejectSecond = true;
  const rejectSecondRoute = async (route) => {
    if (route.request().method() === "POST" && rejectSecond) {
      rejectSecond = false;
      const body = JSON.parse(route.request().postData() || "{}");
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          commandId: body.commandId ?? "",
          projectId: linkedProject.id,
          inputFingerprint: "",
          status: "rejected",
          changed: [],
          jobIds: [],
          issues: [{ code: "revision_conflict", message: "Simulated save conflict", objectId: linkedProject.node, field: null }],
          eventCursor: 1,
        }),
      });
      return;
    }
    await route.continue();
  };
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/commands`, rejectSecondRoute);
  await triggerReplaceWith({
    importId: "imp-fail-2", assetId: seedAssetA, name: "linked-fail-2.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-fail-2");
  await linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-fail-2.png" }).filter({ hasText: "Could not apply to the canvas" }).waitFor();
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/commands`, rejectSecondRoute);

  const prevSrcRetry = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-retry-1", assetId: seedAssetC, name: "linked-retry.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-retry-1");
  await waitForBoundAsset(seedAssetC, prevSrcRetry);
  await linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-fail-2.png" }).waitFor({ state: "detached" });
  const retriedPanelText = await linkedPage.locator(".cw-linked").textContent();
  assert.equal(/linked-fail-2\.png/i.test(retriedPanelText || ""), false, "stale placement-failure row must clear after retry succeeds for the same target");

  let dropCommittedReply = true;
  const lostReplyCommandsRoute = async (route) => {
    if (route.request().method() === "POST" && dropCommittedReply) {
      dropCommittedReply = false;
      const resp = await route.fetch();
      assert.equal(resp.status(), 200);
      await route.abort("failed");
      return;
    }
    await route.continue();
  };
  let failReceiptOnce = true;
  const failReceiptRoute = async (route) => {
    if (failReceiptOnce) {
      failReceiptOnce = false;
      await route.abort("failed");
      return;
    }
    await route.continue();
  };
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/commands`, lostReplyCommandsRoute);
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/receipts/*`, failReceiptRoute);
  const prevSrcLostReply = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-lost-reply-1", assetId: seedAssetA, name: "linked-lost-reply.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-lost-reply-1");
  await waitForBoundAsset(seedAssetA, prevSrcLostReply);
  await linkedPage.waitForTimeout(500);
  const afterLostReplyText = await linkedPage.locator(".cw-linked").textContent();
  assert.equal(/linked-lost-reply\.png/i.test(afterLostReplyText || ""), false, "committed save whose reply was lost must reconcile without a placement-failure row");
  assert.equal(/Could not apply to the canvas/i.test(afterLostReplyText || ""), false);
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/commands`, lostReplyCommandsRoute);
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/receipts/*`, failReceiptRoute);

  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.lostReply = {
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-lost-sel-1",
        assetId,
        name: "linked-lost-sel.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    };
  }, seedAssetD);
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  const lostRow = linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-lost-sel.png" });
  await lostRow.waitFor();
  await lostRow.getByRole("button", { name: "Cancel" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-lost-sel-1"));
  const pollsAfterLostCancel = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  await linkedPage.waitForTimeout(1000);
  assert.equal(await linkedPage.evaluate(() => window.__linkedHarness.pollCount), pollsAfterLostCancel);
  const snapAfterLostCancel = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(snapAfterLostCancel.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId, seedAssetA);

  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.lostReply = {
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-lost-sel-2",
        assetId,
        name: "linked-lost-done.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    };
  }, seedAssetD);
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-lost-done.png" }).waitFor();
  await completeTask("imp-lost-sel-2");
  await linkedPage.waitForFunction(() => !document.querySelector(".cw-linked")?.textContent?.includes("linked-lost-done.png"));
  const pollsAfterLostDone = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  await linkedPage.waitForTimeout(1000);
  assert.equal(await linkedPage.evaluate(() => window.__linkedHarness.pollCount), pollsAfterLostDone);
  const snapAfterLostDone = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(snapAfterLostDone.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId, seedAssetA, "lost-reply selection must never auto-place onto the canvas");

  const prevSrcPrefail = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-prefail-1", assetId: seedAssetB, name: "linked-prefail.png", kind: "image",
    bytesRead: 5, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate(() => {
    const task = window.__linkedHarness.tasks.find((item) => item.importId === "imp-prefail-1");
    if (task) {
      task.status = "failed";
      task.errorCode = "source_offline";
      task.retryable = true;
    }
  });
  const prefailRow = linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-prefail.png" });
  await prefailRow.getByRole("button", { name: "Retry" }).waitFor();
  const pollsAfterPrefail = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  await linkedPage.waitForTimeout(900);
  assert.equal(await linkedPage.evaluate(() => window.__linkedHarness.pollCount), pollsAfterPrefail, "polling must pause while pre-fingerprint task waits for Retry");
  await prefailRow.getByRole("button", { name: "Retry" }).click();
  await completeTask("imp-prefail-1");
  await waitForBoundAsset(seedAssetB, prevSrcPrefail);
  assert.equal(/linked-prefail\.png/i.test((await linkedPage.locator(".cw-linked").textContent()) || ""), false, "retried pre-fingerprint task must resume polling and place on the canvas");

  await triggerReplaceWith({
    importId: "imp-prefail-sup-a", assetId: seedAssetA, name: "linked-prefail-sup-a.png", kind: "image",
    bytesRead: 5, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate(() => {
    const task = window.__linkedHarness.tasks.find((item) => item.importId === "imp-prefail-sup-a");
    if (task) {
      task.status = "failed";
      task.errorCode = "source_offline";
      task.retryable = true;
    }
  });
  const prefailSupRow = linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-prefail-sup-a.png" });
  await prefailSupRow.getByRole("button", { name: "Retry" }).waitFor();
  const prevSrcPrefailSup = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-prefail-sup-b", assetId: seedAssetD, name: "linked-prefail-sup-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await prefailSupRow.getByRole("button", { name: "Retry" }).waitFor({ state: "detached" });
  const prefailSupText = await prefailSupRow.textContent();
  assert.equal(/Cancelled/i.test(prefailSupText || ""), true, `superseded retryable failure must show Cancelled: ${prefailSupText}`);
  assert.equal(/Preparing|Offline/i.test(prefailSupText || ""), false, `superseded retryable failure must not remain Preparing/Offline: ${prefailSupText}`);
  await completeTask("imp-prefail-sup-b");
  await waitForBoundAsset(seedAssetD, prevSrcPrefailSup);
  const pollsAfterSup = await linkedPage.evaluate(() => window.__linkedHarness.pollCount);
  await linkedPage.waitForTimeout(900);
  assert.equal(await linkedPage.evaluate(() => window.__linkedHarness.pollCount), pollsAfterSup, "polling must stop after superseded retryable failure settles");

  await linkedPage.evaluate(() => {
    window.__linkedHarness.deferNextPicker();
  });
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pendingPickers.filter(Boolean).length === 1);
  const prevSrcOverlap = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-overlap-b", assetId: seedAssetC, name: "linked-overlap-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.failNextImportList = 1;
    const idx = window.__linkedHarness.pendingPickers.findIndex(Boolean);
    window.__linkedHarness.resolvePickerAt(idx, {
      __lostReply: true,
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-overlap-a",
        assetId,
        name: "linked-overlap-a.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    });
  }, seedAssetD);
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-overlap-a"));
  assert.equal(
    await linkedPage.evaluate(() => window.__linkedHarness.cancelled.includes("imp-overlap-b")),
    false,
    "stale lost-reply selection A must never cancel newer selection B",
  );
  await completeTask("imp-overlap-b");
  await waitForBoundAsset(seedAssetC, prevSrcOverlap);

  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.failNextImportList = 4;
    window.__linkedHarness.lostReply = {
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-delayed-500",
        assetId,
        name: "linked-delayed-500.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    };
  }, seedAssetB);
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  const delayed500Row = linkedPage.locator(".cw-linked > div").filter({ hasText: "linked-delayed-500.png" });
  await delayed500Row.waitFor();
  const snapDelayed500 = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(snapDelayed500.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId, seedAssetC);
  await delayed500Row.getByRole("button", { name: "Cancel" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-delayed-500"));

  await linkedPage.evaluate(() => {
    window.__linkedHarness.deferNextPicker();
  });
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pendingPickers.filter(Boolean).length === 1);
  const prevSrcDelayed = await targetNode.locator("img").getAttribute("src");
  await triggerReplaceWith({
    importId: "imp-delayed-b", assetId: seedAssetB, name: "linked-delayed-b.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await linkedPage.evaluate((assetId) => {
    const idx = window.__linkedHarness.pendingPickers.findIndex(Boolean);
    window.__linkedHarness.resolvePickerAt(idx, {
      __lostReply: true,
      delayGets: 4,
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-delayed-stale",
        assetId,
        name: "linked-delayed-stale.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    });
  }, seedAssetD);
  await completeTask("imp-delayed-b");
  await waitForBoundAsset(seedAssetB, prevSrcDelayed);
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-delayed-stale"));
  assert.equal(
    await linkedPage.evaluate(() => window.__linkedHarness.cancelled.includes("imp-delayed-b")),
    false,
  );
  const snapDelayedStale = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
  assert.equal(snapDelayedStale.canvasItems.find((entry) => entry.id === linkedProject.node)?.binding?.objectRef?.assetId, seedAssetB);

  await linkedPage.evaluate((tasks) => {
    window.__linkedHarness.queue.push(tasks[0], tasks[1]);
  }, [
    { importId: "imp-ind-1", assetId: seedAssetA, name: "linked-a.png", kind: "image", bytesRead: 10, preview: false, retryable: false, status: "preparing" },
    { importId: "imp-ind-2", assetId: seedAssetD, name: "linked-d.png", kind: "image", bytesRead: 10, preview: false, retryable: false, status: "preparing" },
  ]);
  const referenceButton = linkedPage.getByRole("button", { name: "Reference in place" });
  if (!(await referenceButton.isVisible())) {
    await linkedPage.getByRole("button", { name: "Linked media" }).click();
  }
  const chooser1 = linkedPage.waitForEvent("filechooser");
  await referenceButton.click();
  await (await chooser1).setFiles({ ...picture, name: "ind-1.png" });
  await linkedPage.waitForFunction(() => window.__linkedHarness.tasks.some((item) => item.importId === "imp-ind-1"));
  const chooser2 = linkedPage.waitForEvent("filechooser");
  await referenceButton.click();
  await (await chooser2).setFiles({ ...replacement, name: "ind-2.png" });
  await linkedPage.waitForFunction(() => window.__linkedHarness.tasks.some((item) => item.importId === "imp-ind-2"));
  await completeTask("imp-ind-1");
  await completeTask("imp-ind-2");
  let createdCount = 0;
  for (let attempt = 0; attempt < 80; attempt += 1) {
    const snap = await (await fetch(`${base}/api/creation/projects/${linkedProject.id}`, { headers })).json();
    createdCount = snap.canvasItems.filter((entry) => entry.id !== linkedProject.node && entry.visible !== false).length;
    if (createdCount >= 2) break;
    await linkedPage.waitForTimeout(100);
  }
  assert.equal(createdCount, 2, "independent linked create imports must both complete and place nodes");
  const cancelledAfterIndependent = await linkedPage.evaluate(() => window.__linkedHarness.cancelled);
  assert.equal(cancelledAfterIndependent.includes("imp-ind-1"), false);
  assert.equal(cancelledAfterIndependent.includes("imp-ind-2"), false);

  let takeoverDuringCommit = true;
  const ownershipChangeRoute = async (route) => {
    if (route.request().method() === "POST" && takeoverDuringCommit) {
      takeoverDuringCommit = false;
      const resp = await route.fetch();
      assert.equal(resp.status(), 200);
      const takeResp = await fetch(`${base}/api/creation/projects/${linkedProject.id}/edit-session`, {
        method: "POST",
        headers: {
          "X-OpenDirector-Request": "1",
          "X-OpenDirector-Session": crypto.randomUUID(),
          "X-OpenDirector-Client-Kind": "cli",
        },
      });
      assert.equal(takeResp.status, 200);
      await linkedPage.getByRole("button", { name: "Edit in this window" }).waitFor();
      await route.fulfill({ response: resp });
      return;
    }
    await route.continue();
  };
  await linkedPage.route(`**/api/creation/projects/${linkedProject.id}/commands`, ownershipChangeRoute);
  await triggerReplaceWith({
    importId: "imp-handoff-commit-1", assetId: seedAssetD, name: "linked-handoff.png", kind: "image",
    bytesRead: 10, preview: false, retryable: false, status: "preparing",
  });
  await completeTask("imp-handoff-commit-1");
  await waitForBoundAsset(seedAssetD);
  await linkedPage.waitForTimeout(600);
  const afterHandoffText = await linkedPage.locator(".cw-linked").textContent();
  assert.equal(/linked-handoff\.png/i.test(afterHandoffText || ""), false, "ownership change after server commit must reconcile without a placement-failure row");
  assert.equal(/Could not apply to the canvas/i.test(afterHandoffText || ""), false);
  await linkedPage.unroute(`**/api/creation/projects/${linkedProject.id}/commands`, ownershipChangeRoute);

  await linkedPage.getByRole("button", { name: "Edit in this window" }).click();
  await linkedPage.getByRole("button", { name: "Edit in this window" }).waitFor({ state: "detached" });
  await linkedPage.evaluate(() => {
    window.__linkedHarness.deferNextPicker();
  });
  await targetNode.click({ button: "right" });
  await linkedPage.getByRole("menuitem", { name: "Replace asset" }).click();
  await linkedPage.waitForFunction(() => window.__linkedHarness.pendingPickers.filter(Boolean).length === 1);
  const projectUrlBeforeSwitch = linkedPage.url();
  await linkedPage.locator(".cw-project-chevron").click();
  await linkedPage.locator(".cw-project-option").filter({ hasText: project.title }).click();
  await targetNode.waitFor({ state: "detached" });
  await linkedPage.waitForFunction((prevUrl) => location.href !== prevUrl, projectUrlBeforeSwitch);
  await linkedPage.evaluate((assetId) => {
    window.__linkedHarness.failNextImportList = 1;
    window.__linkedHarness.failDeletesById["imp-switch-lost-a"] = 1;
    const idx = window.__linkedHarness.pendingPickers.findIndex(Boolean);
    window.__linkedHarness.resolvePickerAt(idx, {
      __lostReply: true,
      errorCode: "storage_unavailable",
      serverTask: {
        importId: "imp-switch-lost-a",
        assetId,
        name: "linked-switch-lost.png",
        kind: "image",
        bytesRead: 5,
        preview: false,
        retryable: false,
        status: "preparing",
      },
    });
  }, seedAssetB);
  await linkedPage.waitForFunction(() => window.__linkedHarness.cancelled.includes("imp-switch-lost-a"));
  assert.equal(
    await linkedPage.evaluate(() => window.__linkedHarness.deleteAttemptsById["imp-switch-lost-a"]),
    2,
    "transient DELETE 500 must be retried until cancellation succeeds",
  );
  await linkedPage.waitForTimeout(400);
  const switchedPanelText = await linkedPage.locator(".cw-linked").textContent().catch(() => "");
  assert.equal(/linked-switch-lost\.png/i.test(switchedPanelText || ""), false, "lost selection from previous project must not appear in switched project");

  assert.deepEqual(linkedErrors, []);
  await linkedPage.close();

  console.log("Replacing node media uploads and keeps the saved asset");
} finally {
  await browser.close();
}
