import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";
import { sendWorkspaceCommand } from "../support/workspaceCommand.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
const headers = { "X-OpenDirector-Request": "1", "Content-Type": "application/json" };

async function call(path, body) {
  const response = await fetch(api + path, { headers, ...(body ? { method: "POST", body: JSON.stringify(body) } : {}) });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}

assert.equal((await call("/api/creation-test-health")).isolated, true);
const browser = await launchBrowser();
const page = await browser.newPage({ locale: "en-US", viewport: { width: 1600, height: 1000 } });
await page.addInitScript(() => localStorage.setItem("opendirector.modelSetup.v1", "dismissed"));
page.setDefaultTimeout(15000);
const projectId = crypto.randomUUID();
const projectPath = `/api/creation/projects/${projectId}`;
try {
  await call(`${projectPath}/commands`, {
    commandId: crypto.randomUUID(), projectId,
    type: "project.create", payload: { name: `Undo retry ${projectId.slice(0, 8)}` },
  });
  await page.goto(`${base}/ai-tool/ai-canvas/${projectId}?creation=unified`);
  await page.getByText("Saved on this device", { exact: true }).waitFor();
  const chatToggle = page.locator(".cw-chat-button");
  if (await chatToggle.getAttribute("aria-expanded") === "false") await chatToggle.click();
  await page.locator(".cw-assistant-panel:not([hidden])").waitFor();
  headers["X-OpenDirector-Session"] = await page.evaluate(async () => (await import("/src/backend/api.ts")).sessionId);

  const create = async (x, y, title) => {
    const id = crypto.randomUUID();
    await call(`${projectPath}/commands`, {
      commandId: crypto.randomUUID(), projectId,
      type: "canvas.show",
      payload: {
        item: {
          id, projectId, kind: "image", position: { x, y },
          width: 352, height: 528, title, binding: { role: "empty" },
        },
      },
    });
    await page.locator(`.react-flow__node[data-id="${id}"]`).waitFor({ state: "attached" });
    return id;
  };
  const transform = () => page.locator(".react-flow__viewport").getAttribute("style");
  const checkCentered = async (id) => {
    await page.waitForFunction((nodeId) => {
      const node = document.querySelector(`.react-flow__node[data-id="${nodeId}"]`).getBoundingClientRect();
      const canvas = document.querySelector(".cw-canvas-region").getBoundingClientRect();
      const left = canvas.left + (canvas.width < 700 ? 64 : 80), right = canvas.right - 20;
      return node.left > left - 5 && node.right < right + 10 && node.top > canvas.top + 72 && node.bottom < canvas.bottom - 65 &&
        Math.abs((node.left + node.right) / 2 - (left + right) / 2) < 50;
    }, id);
  };
  const shown = (id) => page.locator(`.react-flow__node[data-id="${id}"]`);
  const selection = () => page.locator(".react-flow__node.selected").evaluateAll((nodes) => nodes.map((node) => node.dataset.id).sort());
  const readProject = () => call(projectPath);
  const waitForWorkspaceSaveIdle = async () => {
    const saved = page.locator(".cw-save-status .saved");
    await saved.waitFor({ state: "attached" });
    await page.evaluate(() => new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await saved.waitFor({ state: "attached" });
  };

  const first = await create(0, 0, "Race target");
  const second = await create(7000, 3000, "Focus anchor");
  await checkCentered(second);
  await page.waitForTimeout(250);
  const canvas = await page.locator(".cw-canvas-region").boundingBox();
  const panX = canvas.x + canvas.width / 2, panY = canvas.y + canvas.height - 160;
  await page.mouse.move(panX, panY);
  await page.mouse.down({ button: "middle" });
  await page.mouse.move(panX + 100, panY + 30, { steps: 5 });
  await page.mouse.up({ button: "middle" });
  await page.waitForTimeout(250);
  await page.locator(".cw-workspace").focus();
  await page.keyboard.press("Escape");
  await shown(second).locator(".cw-node-placeholder").click({ position: { x: 8, y: 8 } });
  await page.waitForTimeout(250);
  assert.deepEqual(await selection(), [second]);

  const editor = page.locator(".cw-assistant-panel [contenteditable=true]").first();
  await editor.fill("保留视图与焦点");

  const hidden = await sendWorkspaceCommand({
    projectId, type: "canvas.hide", payload: { itemId: first }, itemId: first,
    call, readProject, waitSaveIdle: waitForWorkspaceSaveIdle,
  });
  await shown(first).waitFor({ state: "detached" });
  await page.waitForTimeout(250);
  const hiddenItem = (await readProject()).canvasItems.find((item) => item.id === first);
  assert.equal(hiddenItem.visible, false);
  const beforeUndo = await transform(), selectedBeforeUndo = await selection();
  assert.deepEqual(selectedBeforeUndo, [second]);
  assert.ok(await editor.evaluate((element) => element === document.activeElement));

  const oldReadRevision = hiddenItem.revision;
  const oldBumpCommandId = crypto.randomUUID();
  const oldBump = await call(`${projectPath}/commands`, {
    commandId: oldBumpCommandId, projectId,
    type: "canvas.update", payload: { itemId: first, title: "Old one-shot bump" },
    expectedVersions: [{ objectType: "canvas_item", id: first, revision: oldReadRevision }],
  });
  assert.equal(oldBump.status, "applied");
  const oldBumpRevision = (await readProject()).canvasItems.find((item) => item.id === first).revision;
  assert.equal(oldBumpRevision, oldReadRevision + 1);

  const oldUndoCommandId = crypto.randomUUID();
  const oldUndo = await call(`${projectPath}/commands`, {
    commandId: oldUndoCommandId, projectId,
    type: "history.undo", payload: { targetCommandId: hidden.commandId },
    expectedVersions: [{ objectType: "canvas_item", id: first, revision: oldReadRevision }],
  });
  assert.equal(oldUndo.status, "rejected");
  assert.deepEqual(
    oldUndo.issues.map(({ code, objectId }) => ({ code, objectId })),
    [{ code: "revision_conflict", objectId: first }],
  );

  const helperAttempts = [];
  let helperReadRevision;
  const interleavedRead = async () => {
    const snapshot = await readProject();
    helperReadRevision = snapshot.canvasItems.find((item) => item.id === first).revision;
    return snapshot;
  };
  const interleavedCall = async (path, body) => {
    if (body.type !== "history.undo") return call(path, body);
    const attempt = helperAttempts.length + 1;
    const readRevision = helperReadRevision;
    let concurrentBump;
    if (attempt === 1) {
      const bumpCommandId = crypto.randomUUID();
      const bump = await call(path, {
        commandId: bumpCommandId, projectId,
        type: "canvas.update", payload: { itemId: first, title: "Retry bump" },
        expectedVersions: [{ objectType: "canvas_item", id: first, revision: readRevision }],
      });
      assert.equal(bump.status, "applied");
      const revisionAfter = (await readProject()).canvasItems.find((item) => item.id === first).revision;
      assert.equal(revisionAfter, readRevision + 1);
      concurrentBump = { commandId: bumpCommandId, status: bump.status, revisionAfter };
    }
    const receipt = await call(path, body);
    helperAttempts.push({
      attempt,
      readRevision,
      expectedVersions: body.expectedVersions,
      commandId: body.commandId,
      status: receipt.status,
      issues: receipt.issues,
      ...(concurrentBump ? { concurrentBump } : {}),
    });
    return receipt;
  };
  const undone = await sendWorkspaceCommand({
    projectId, type: "history.undo", payload: { targetCommandId: hidden.commandId },
    itemId: first, call: interleavedCall, readProject: interleavedRead,
    waitSaveIdle: waitForWorkspaceSaveIdle,
  });

  assert.equal(helperAttempts.length, 2);
  assert.equal(helperAttempts[0].status, "rejected");
  assert.deepEqual(
    helperAttempts[0].issues.map(({ code, objectId }) => ({ code, objectId })),
    [{ code: "revision_conflict", objectId: first }],
  );
  assert.equal(helperAttempts[0].concurrentBump.revisionAfter, helperAttempts[1].readRevision);
  assert.equal(helperAttempts[1].status, "applied");
  assert.equal(helperAttempts[1].expectedVersions[0].revision, helperAttempts[1].readRevision);
  assert.notEqual(helperAttempts[0].commandId, helperAttempts[1].commandId);
  assert.equal(undone.commandId, helperAttempts[1].commandId);

  await shown(first).waitFor({ state: "attached" });
  await page.waitForTimeout(350);
  assert.equal(await transform(), beforeUndo, "undoing against a concurrent revision must retain the viewport");
  assert.deepEqual(await selection(), selectedBeforeUndo, "undoing against a concurrent revision must retain selection");
  assert.ok(await editor.evaluate((element) => element === document.activeElement), "undoing against a concurrent revision must retain assistant focus");
  assert.ok((await editor.innerText()).includes("保留视图与焦点"), "undoing against a concurrent revision must retain the assistant draft");

  const finalSnapshot = await readProject();
  const finalFirst = finalSnapshot.canvasItems.find((item) => item.id === first);
  assert.equal(finalFirst.visible, true);
  assert.equal(finalFirst.title, "Retry bump");
  assert.equal(finalFirst.revision, helperAttempts[1].readRevision + 1);
  assert.deepEqual(
    finalSnapshot.canvasItems.map((item) => item.position),
    [{ x: 0, y: 0 }, { x: 7000, y: 3000 }],
  );
  assert.equal(finalSnapshot.jobs.length, 0);
  const historyEntries = await call(`${projectPath}/history`);
  const hiddenHistory = historyEntries.filter((entry) => entry.commandId === hidden.commandId);
  assert.deepEqual(
    hiddenHistory.map(({ commandId, type, state }) => ({ commandId, type, state })),
    [{ commandId: hidden.commandId, type: "canvas.hide", state: "undone" }],
  );

  console.log(JSON.stringify({
    passed: true,
    oldOneShot: {
      readRevision: oldReadRevision,
      expectedRevision: oldReadRevision,
      bumpCommandId: oldBumpCommandId,
      bumpStatus: oldBump.status,
      bumpRevisionAfter: oldBumpRevision,
      commandId: oldUndoCommandId,
      status: oldUndo.status,
      issues: oldUndo.issues,
    },
    helperAttempts,
    final: {
      commandId: undone.commandId,
      status: undone.status,
      revision: finalFirst.revision,
      visible: finalFirst.visible,
      title: finalFirst.title,
      historyState: hiddenHistory[0].state,
      viewportRetained: true,
      selection: selectedBeforeUndo,
      editorFocused: true,
      jobs: finalSnapshot.jobs.length,
    },
  }));
} finally {
  await browser.close();
}
