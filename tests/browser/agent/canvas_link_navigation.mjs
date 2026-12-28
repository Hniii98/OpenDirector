import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { launchBrowser } from "../engine.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
const evidence = process.env.EVIDENCE_DIR;
const headers = { "X-OpenDirector-Request": "1", "Content-Type": "application/json" };
const groupedVideo = readFileSync(new URL("../../fixtures/timeline-text/visual-a.mp4", import.meta.url)).toString("base64");

async function call(path, body) {
  const response = await fetch(api + path, {
    headers,
    ...(body ? { method: "POST", body: JSON.stringify(body) } : {}),
  });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}

const browser = await launchBrowser();
const page = await browser.newPage({
  locale: "en-US",
  viewport: { width: 1600, height: 1000 },
  ...(evidence ? { recordVideo: { dir: evidence, size: { width: 1600, height: 1000 } } } : {}),
});
await page.addInitScript(() => {
  localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
  localStorage.setItem("opendirector.locale.v1", "en-US");
});
const stubRuntime = (target) => target.route("**/assistant/runtimes/default/status", (route) => route.fulfill({ json: {
  id: "default", label: "Default", group: "default", modelSource: "settings", modelOverride: false,
  engine: "default", supportsSkills: true, supportsAsk: true, available: true, status: "ready",
} }));
await stubRuntime(page);
page.setDefaultTimeout(20000);
const errors = [];
page.on("pageerror", (error) => errors.push(error.message));
const shot = async (name) => {
  if (evidence) await page.screenshot({ path: `${evidence}/${name}.png` });
};

const health = await (
  await page.request.get(base + "/api/creation-test-health", {
    headers: { "X-OpenDirector-Request": "1" },
  })
).json();
assert.equal(health.isolated, true, "Never use real projects or model endpoints");
assert.equal(health.assistantFixture, true, "Requires creation_server.py --assistant-fixture");

const bootstrap = (url) => url.origin === new URL(base).origin && url.pathname === "/";
await page.route(bootstrap, (route) =>
  route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }),
);
await page.goto(base + "/");

const fixture = await page.evaluate(async ({ groupedVideo }) => {
  const { createDocument, createNode } = await import("/src/features/providers/model.ts");
  const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
  const { releaseBackendProject } = await import("/src/backend/projects.ts");
  const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
  const destinationNode = createNode("text", { x: 120, y: 140 }, { title: "Destination item" });
  const destinationHidden = createNode("text", { x: 620, y: 140 }, { title: "Hidden destination" });
  const destination = await importWorkspaceDocument({
    ...createDocument("Destination project"),
    nodes: [destinationNode],
    hiddenNodes: [],
    edges: [],
  });
  const destinationClient = creationClient(destination.id);
  await destinationClient.command("canvas.show", {
    item: {
      id: destinationHidden.id,
      projectId: destination.id,
      kind: "text",
      title: destinationHidden.data.title,
      position: destinationHidden.position,
      width: destinationHidden.width,
      height: destinationHidden.height,
      binding: { role: "empty" },
    },
  });
  const hiddenDestinationItem = destinationClient.snapshot.canvasItems.find(
    (candidate) => candidate.id === destinationHidden.id,
  );
  await destinationClient.command(
    "canvas.hide",
    { itemId: destinationHidden.id },
    [objectVersion("canvas_item", hiddenDestinationItem)],
  );
  const missingDestinationNode = createNode("text", { x: 120, y: 140 }, { title: "Missing destination anchor" });
  const missingDestination = await importWorkspaceDocument({
    ...createDocument("Missing destination project"),
    nodes: [missingDestinationNode],
    hiddenNodes: [],
    edges: [],
  });
  await releaseBackendProject();
  const first = createNode("text", { x: 120, y: 140 }, { title: "Finished note" });
  const group = createNode("group", { x: 900, y: 120 }, { title: "Video group" });
  group.width = 360;
  group.height = 240;
  const groupedClip = createNode("video", { x: 40, y: 40 }, {
    title: "grouped-clip.mp4",
    src: "data:video/mp4;base64," + groupedVideo,
    mediaRole: "asset",
    media: { width: 160, height: 90, durationSeconds: 1 },
  });
  groupedClip.parentId = group.id;
  groupedClip.width = 240;
  groupedClip.height = 140;
  const saved = await importWorkspaceDocument({
    ...createDocument("Canvas links"),
    nodes: [first, group, groupedClip],
    hiddenNodes: [],
    edges: [],
  });
  const client = creationClient(saved.id);
  await client.command("asset.writeText", { name: "notes.md", text: "v1" });
  const asset = client.snapshot.assets.find((candidate) => candidate.name === "notes.md");
  const item = client.snapshot.canvasItems.find((candidate) => candidate.id === first.id);
  await client.command(
    "canvas.materialize",
    {
      itemId: item.id,
      asset: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: asset.kind },
    },
    [objectVersion("canvas_item", item)],
  );
  await releaseBackendProject();
  return {
    id: saved.id,
    itemId: item.id,
    assetId: asset.id,
    groupId: group.id,
    groupedVideoId: groupedClip.id,
    destinationId: destination.id,
    destinationItemId: destinationNode.id,
    destinationHiddenId: destinationHidden.id,
    destinationRemovedId: crypto.randomUUID(),
    destinationMissingId: missingDestination.id,
  };
}, { groupedVideo });
await page.unroute(bootstrap);

const url = `${base}/ai-tool/ai-canvas/${fixture.id}?creation=unified`;
const node = page.locator(`.react-flow__node[data-id="${fixture.itemId}"]`);
const panel = page.locator(".cw-assistant-panel:not([hidden])");
const actions = panel.locator(".cw-assistant-message.is-assistant").last().getByRole("group", { name: "Canvas link actions" });
const visible = async () =>
  (await call(`/api/creation/projects/${fixture.id}`)).canvasItems.find(
    (candidate) => candidate.id === fixture.itemId,
  ).visible;
const send = async (text) => {
  await openChat();
  await panel.getByText("fixture-agent").first().waitFor();
  const before = await panel.locator(".cw-chat-markdown a, .cw-chat-markdown canvas-reference").count();
  const composer = panel.locator("[contenteditable=true]").first();
  await composer.fill(text);
  await panel.getByRole("button", { name: "Send message" }).click();
  await page.waitForFunction(
    (count) => document.querySelectorAll(".cw-assistant-panel .cw-chat-markdown a, .cw-assistant-panel .cw-chat-markdown canvas-reference").length > count,
    before,
  );
};
const selected = (id) =>
  page.waitForFunction(
    (target) => document.querySelectorAll(`.react-flow__node.selected[data-id="${target}"]`).length === 1,
    id,
  );

const lastLink = () => panel.getByText("Linked item", { exact: true }).last();
const openChat = async () => {
  if (!(await page.locator(".cw-assistant-panel").first().isVisible())) {
    await page.locator(".cw-chat-button").click();
  }
  await panel.waitFor();
};

try {
  await page.goto(url);
  await page.locator(".react-flow__node").first().waitFor();
  if (await page.getByRole("button", { name: "Edit in this window" }).count()) {
    await page.getByRole("button", { name: "Edit in this window" }).click();
  }
  await page.locator('.cw-workspace[data-edit-mode="edit"]').waitFor();
  await page.getByText("Saved on this device", { exact: true }).waitFor();
  await openChat();
  await panel.getByText("fixture-agent").first().waitFor();
  await call("/api/creation-test-assistant-gate", { open: false });
  const streamComposer = panel.locator("[contenteditable=true]").first();
  await streamComposer.fill(`Canvas link: #canvas:${fixture.itemId}`);
  await panel.getByRole("button", { name: "Send message" }).click();
  await panel.locator(".cw-chat-markdown").filter({ hasText: "Here it is: Linked item" }).waitFor();
  assert.equal(
    await panel.locator(".cw-chat-markdown a, .cw-chat-markdown canvas-reference").count(),
    0,
    "streamed project references stay plain until the completed reply persists canvasLinks",
  );
  await shot("01a-streaming-en");
  await call("/api/creation-test-assistant-gate", { open: true });
  await panel.locator(".cw-chat-markdown a").first().waitFor();
  await shot("01-reply-link-en");

  await lastLink().click();
  await selected(fixture.itemId);
  assert.equal(await visible(), true, "navigation must not change visibility");
  assert.equal(await actions.count(), 0, "a visible target needs no extra action");
  await shot("02-navigation-en");

  await page.reload();
  await page.locator(".react-flow__node").first().waitFor();
  if (await page.getByRole("button", { name: "Edit in this window" }).count()) {
    await page.getByRole("button", { name: "Edit in this window" }).click();
  }
  await page.locator('.cw-workspace[data-edit-mode="edit"]').waitFor();
  await page.getByText("Saved on this device", { exact: true }).waitFor();
  await openChat();
  await lastLink().waitFor();
  await lastLink().click();
  await selected(fixture.itemId);
  assert.equal(await visible(), true, "a reloaded reply keeps a working link");
  await shot("02b-navigation-after-reload-en");

  await page.evaluate(async ({ projectId, itemId }) => {
    const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
    const client = creationClient(projectId);
    await client.refresh();
    const item = client.snapshot.canvasItems.find((candidate) => candidate.id === itemId);
    await client.command("canvas.hide", { itemId }, [objectVersion("canvas_item", item)]);
  }, { projectId: fixture.id, itemId: fixture.itemId });
  await page.waitForFunction(
    (id) => document.querySelectorAll(`.react-flow__node[data-id="${id}"]`).length === 0,
    fixture.itemId,
  );

  assert.equal(await node.count(), 0, "the target starts hidden");
  await lastLink().click();
  await actions.waitFor();
  assert.equal(await actions.getByRole("status").innerText(), "This link points to a hidden canvas item.");
  assert.equal(await node.count(), 0, "a navigation click must leave the target hidden");
  assert.equal(await visible(), false);
  await shot("03-hidden-hint-en");

  await actions.getByRole("button", { name: "Show it on the canvas" }).click();
  await node.waitFor();
  assert.equal(await visible(), true, "the explicit reveal applies canvas.show");
  await openChat();
  assert.equal(await lastLink().count(), 1, "the conversation survives a reveal");
  await shot("04-revealed-en");

  await page.route(bootstrap, (route) =>
    route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }),
  );
  await page.goto(base + "/");
  const extra = await page.evaluate(async ({ projectId, assetId }) => {
    const { createNode } = await import("/src/features/providers/model.ts");
    const { openWorkspaceProject } = await import("/src/backend/workspace.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
    await openWorkspaceProject({ id: projectId });
    const client = creationClient(projectId);
    await client.refresh();
    const asset = client.snapshot.assets.find((candidate) => candidate.id === assetId);
    const copy = createNode("text", { x: 620, y: 140 }, { title: "Second copy" });
    await client.command("canvas.show", {
      item: {
        id: copy.id,
        projectId,
        kind: "text",
        title: copy.data.title,
        position: copy.position,
        width: copy.width,
        height: copy.height,
        binding: { role: "empty" },
      },
    });
    const item = client.snapshot.canvasItems.find((candidate) => candidate.id === copy.id);
    await client.command(
      "canvas.materialize",
      {
        itemId: item.id,
        asset: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: asset.kind },
      },
      [objectVersion("canvas_item", item)],
    );
    const hidden = createNode("text", { x: 620, y: 420 }, { title: "Hidden copy" });
    await client.command("canvas.show", {
      item: {
        id: hidden.id,
        projectId,
        kind: "text",
        title: hidden.data.title,
        position: hidden.position,
        width: hidden.width,
        height: hidden.height,
        binding: { role: "empty" },
      },
    });
    const hiddenItem = client.snapshot.canvasItems.find((candidate) => candidate.id === hidden.id);
    await client.command(
      "canvas.materialize",
      {
        itemId: hiddenItem.id,
        asset: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: asset.kind },
      },
      [objectVersion("canvas_item", hiddenItem)],
    );
    await client.refresh();
    const materialized = client.snapshot.canvasItems.find((candidate) => candidate.id === hidden.id);
    await client.command(
      "canvas.hide",
      { itemId: hidden.id },
      [objectVersion("canvas_item", materialized)],
    );
    await releaseBackendProject();
    return { hiddenCopyId: hidden.id };
  }, { projectId: fixture.id, assetId: fixture.assetId });
  fixture.hiddenCopyId = extra.hiddenCopyId;
  await page.unroute(bootstrap);
  await page.goto(url);
  await page.getByText("Saved on this device", { exact: true }).waitFor();

  await send("Canvas link: notes.md");
  await lastLink().click();
  await actions.waitFor();
  const options = actions.getByRole("button");
  assert.equal(await options.count(), 3, "an ambiguous link offers every represented canvas target");
  assert.equal(await actions.getByRole("button", { name: "notes.md", exact: true }).count(), 0);
  await shot("05-ambiguous-en");

  await actions.getByRole("button", { name: /Hidden copy/ }).click();
  await actions.getByRole("status").waitFor();
  assert.equal(
    await actions.getByRole("status").innerText(),
    "This link points to a hidden canvas item.",
    "choosing a hidden candidate asks for the reveal",
  );
  await actions.getByRole("button", { name: "Show it on the canvas" }).click();
  await selected(fixture.hiddenCopyId);

  await lastLink().click();
  await actions.waitFor();
  await actions.getByRole("button", { name: "Second copy" }).click();
  await page.waitForFunction(() => document.querySelectorAll(".react-flow__node.selected").length === 1);

  const removedAsset = await page.evaluate(async ({ projectId }) => {
    const { creationClient } = await import("/src/backend/creationClient.ts");
    const { headers } = await import("/src/backend/api.ts");
    const client = creationClient(projectId);
    await client.refresh();
    await client.command("asset.writeText", { name: "removed.md", text: "removed" });
    const written = client.snapshot.assets.find((candidate) => candidate.name === "removed.md");
    const preview = await fetch(`/api/creation/projects/${projectId}/asset-delete-preview`, {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify({ assetIds: [written.id], clearHistory: false }),
    }).then((response) => response.json());
    return { id: written.id, revision: written.revision, fingerprint: preview.fingerprint, canDelete: preview.canDelete };
  }, { projectId: fixture.id });
  await send("Canvas link: removed.md");
  await lastLink().click();
  await actions.waitFor();
  assert.equal(await actions.getByRole("status").innerText(), "This item is not on the canvas yet.");
  const removedStatus = await page.evaluate(async ({ projectId, asset }) => {
    const { creationClient } = await import("/src/backend/creationClient.ts");
    const client = creationClient(projectId);
    await client.refresh();
    const receipt = await client.command(
      "asset.delete",
      { assetIds: [asset.id], clearHistory: false },
      [{ objectType: "asset", id: asset.id, revision: asset.revision }],
      asset.fingerprint,
    );
    return receipt.status;
  }, { projectId: fixture.id, asset: removedAsset });
  assert.equal(removedStatus, "applied");
  await lastLink().click();
  await actions.getByRole("status").filter({ hasText: "This linked item is not in the project." }).waitFor();
  assert.equal(await actions.getByRole("button").count(), 0);
  await shot("08-missing-en");

  await page.evaluate(async ({ projectId }) => {
    const { creationClient } = await import("/src/backend/creationClient.ts");
    const client = creationClient(projectId);
    await client.refresh();
    await client.command("asset.writeText", { name: "unplaced.md", text: "draft" });
  }, { projectId: fixture.id });

  await send("Canvas link: unplaced.md");
  await lastLink().click();
  await actions.waitFor();
  assert.equal(
    await actions.getByRole("status").innerText(),
    "This item is not on the canvas yet.",
  );
  await shot("05b-materialize-hint-en");
  const nodesBefore = await page.locator(".react-flow__node").count();
  await actions.getByRole("button", { name: "Add it to the canvas" }).click();
  await page.waitForFunction(
    (count) => document.querySelectorAll(".react-flow__node").length > count,
    nodesBefore,
  );
  await openChat();
  await shot("05c-materialized-en");
  const liveResolved = page.waitForResponse(
    (response) =>
      response
        .url()
        .includes(`/api/creation/projects/${fixture.id}/assistant/canvas-links/resolve`) &&
      response.request().method() === "POST",
  );
  await lastLink().click();
  assert.equal((await (await liveResolved).json()).status, "focused");
  await page.evaluate(() => new Promise((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(resolve)),
  ));
  assert.equal(
    await actions.count(),
    0,
    "a persisted materialize link resolves to the placed item on click",
  );

  await send("Canvas link: notes.md");
  await lastLink().click();
  await actions.waitFor();
  await actions.getByRole("button", { name: "Second copy" }).click();
  await page.waitForFunction(() => document.querySelectorAll(".react-flow__node.selected").length === 1);
  assert.equal(await actions.count(), 0);

  const crossProject = `project:${fixture.destinationId}/canvas:${fixture.destinationItemId}`;
  await send(`Canvas link: ${crossProject}`);
  await lastLink().click();
  await actions.waitFor();
  assert.equal(
    await actions.getByRole("status").innerText(),
    `This link points to another project. · ${fixture.destinationId}`,
  );
  await shot("07a-open-project-hint-en");
  const popup = page.waitForEvent("popup");
  await actions.getByRole("button", { name: "Open project" }).click();
  const opened = await popup;
  await opened.waitForLoadState("domcontentloaded");
  await opened.getByText("Saved on this device", { exact: true }).waitFor();
  await opened
    .locator(`.react-flow__node.selected[data-id="${fixture.destinationItemId}"]`)
    .waitFor();
  const destinationUrl = new URL(opened.url());
  assert.equal(destinationUrl.pathname, `/projects/${fixture.destinationId}`);
  assert.equal(
    destinationUrl.searchParams.get("focus"),
    null,
    "the routed focus is consumed once",
  );
  if (evidence) await opened.screenshot({ path: `${evidence}/07-open-project-en.png` });
  await opened.close();
  await page.context().addInitScript(() => {
    const original = window.setTimeout.bind(window);
    window.setTimeout = (handler, timeout, ...args) =>
      original(
        handler,
        typeof timeout === "number" && timeout >= 3000 && timeout <= 10000
          ? timeout * 20
          : timeout,
        ...args,
      );
  });

  const hiddenCrossProject = `project:${fixture.destinationId}/canvas:${fixture.destinationHiddenId}`;
  await send(`Canvas link: ${hiddenCrossProject}`);
  await lastLink().click();
  await actions.waitFor();
  assert.equal(
    await actions.getByRole("status").innerText(),
    `This link points to another project. · ${fixture.destinationId}`,
  );
  const hiddenPopup = page.waitForEvent("popup");
  await actions.getByRole("button", { name: "Open project" }).click();
  const hiddenOpened = await hiddenPopup;
  await hiddenOpened.getByText("Saved on this device", { exact: true }).waitFor();
  const hiddenToast = hiddenOpened.locator(".cw-toast").filter({ hasText: "This link points to a hidden canvas item." });
  await hiddenToast.waitFor();
  if (evidence) await hiddenOpened.screenshot({ path: `${evidence}/07b-open-project-hidden-en.png` });
  await hiddenOpened.getByRole("button", { name: "Show it on the canvas" }).click();
  await hiddenOpened.locator(`.react-flow__node.selected[data-id="${fixture.destinationHiddenId}"]`).waitFor();
  await hiddenOpened.close();

  const missingCrossProject = `project:${fixture.destinationMissingId}/canvas:${fixture.destinationRemovedId}`;
  await send(`Canvas link: ${missingCrossProject}`);
  await lastLink().click();
  await actions.waitFor();
  assert.equal(
    await actions.getByRole("status").innerText(),
    `This link points to another project. · ${fixture.destinationMissingId}`,
  );
  const missingPopup = page.waitForEvent("popup");
  await actions.getByRole("button", { name: "Open project" }).click();
  const missingOpened = await missingPopup;
  const missingToast = missingOpened.locator(".cw-toast").filter({ hasText: "This linked item is not in the project." });
  await missingToast.waitFor();
  if (evidence) await missingOpened.screenshot({ path: `${evidence}/07c-open-project-missing-en.png` });
  await missingOpened.getByText("Saved on this device", { exact: true }).waitFor();
  await missingOpened.close();

  await send("Canvas link: grouped-clip.mp4");
  await page.reload();
  await page.locator(".react-flow__node").first().waitFor();
  if (await page.getByRole("button", { name: "Edit in this window" }).count()) {
    await page.getByRole("button", { name: "Edit in this window" }).click();
  }
  await page.locator('.cw-workspace[data-edit-mode="edit"]').waitFor();
  await page.getByText("Saved on this device", { exact: true }).waitFor();
  await openChat();
  await lastLink().click();
  await selected(fixture.groupedVideoId);
  assert.equal(await page.locator(`.react-flow__node[data-id="${fixture.groupId}"]`).count(), 1);
  await shot("02c-grouped-video-after-reopen-en");

  await page.evaluate(() => localStorage.setItem("opendirector.workspaceMode.v1", "agent"));
  await page.reload();
  await page.getByText("Saved on this device", { exact: true }).waitFor();
  await page.locator('.cw-workspace[data-workspace-mode="agent"]').waitFor();
  await openChat();
  await send(`Canvas link: canvas:${fixture.itemId}`);
  await lastLink().click();
  await selected(fixture.itemId);
  await page.locator('.cw-workspace[data-workspace-mode="canvas"][data-canvas-visible="true"]').waitFor();
  await panel.waitFor();
  await shot("09-agent-mode-en");

  const chineseProject = await page.evaluate(async () => {
    const { createDocument, createNode } = await import("/src/features/providers/model.ts");
    const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
    const nodes = [
      createNode("text", { x: 120, y: 140 }, { title: "Finished note" }),
      createNode("text", { x: 620, y: 140 }, { title: "Second copy" }),
    ];
    const saved = await importWorkspaceDocument({
      ...createDocument("Canvas links zh"),
      nodes,
      hiddenNodes: [],
      edges: [],
    });
    const client = creationClient(saved.id);
    await client.command("asset.writeText", { name: "notes.md", text: "v1" });
    const asset = client.snapshot.assets.find((candidate) => candidate.name === "notes.md");
    for (const node of nodes) {
      const item = client.snapshot.canvasItems.find((candidate) => candidate.id === node.id);
      await client.command(
        "canvas.materialize",
        {
          itemId: item.id,
          asset: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: asset.kind },
        },
        [objectVersion("canvas_item", item)],
      );
    }
    await releaseBackendProject();
    return saved.id;
  });
  const narrowProject = await page.evaluate(async () => {
    const { createDocument, createNode } = await import("/src/features/providers/model.ts");
    const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
    const { releaseBackendProject } = await import("/src/backend/projects.ts");
    const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
    const node = createNode("text", { x: 120, y: 140 }, { title: "Narrow note" });
    const saved = await importWorkspaceDocument({
      ...createDocument("Canvas links narrow"),
      nodes: [node],
      hiddenNodes: [],
      edges: [],
    });
    const client = creationClient(saved.id);
    await client.command("asset.writeText", { name: "notes.md", text: "v1" });
    const asset = client.snapshot.assets.find((candidate) => candidate.name === "notes.md");
    const item = client.snapshot.canvasItems.find((candidate) => candidate.id === node.id);
    await client.command(
      "canvas.materialize",
      {
        itemId: item.id,
        asset: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: asset.kind },
      },
      [objectVersion("canvas_item", item)],
    );
    await client.command("asset.writeText", { name: "preview-draft.md", text: "preview" });
    await releaseBackendProject();
    return { id: saved.id, itemId: item.id };
  });
  const recording = page.video();
  await page.close();
  if (evidence && recording) await recording.saveAs(`${evidence}/canvas-links-en.webm`);

  const stale = await browser.newPage({ locale: "en-US", viewport: { width: 1600, height: 1000 } });
  stale.setDefaultTimeout(20000);
  stale.on("pageerror", (error) => errors.push(error.message));
  try {
    let stripped = false;
    await stale.route(`**/api/creation/projects/${fixture.id}/open-canvas`, async (route) => {
      if (stripped) {
        await route.continue();
        return;
      }
      stripped = true;
      const response = await route.fetch();
      const body = await response.json();
      body.snapshot.canvasItems = body.snapshot.canvasItems.filter(
        (candidate) => candidate.id !== fixture.itemId,
      );
      await route.fulfill({ response, json: body });
    });
    await stale.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
      localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
    });
    await stubRuntime(stale);
    await stale.goto(`${base}/projects/${fixture.id}`);
    await stale.getByText("Saved on this device", { exact: true }).waitFor();
    if (!(await stale.locator(".cw-assistant-panel").first().isVisible())) {
      await stale.locator(".cw-chat-button").click();
    }
    const stalePanel = stale.locator(".cw-assistant-panel:not([hidden])");
    await stalePanel.waitFor();
    await stalePanel.getByText("fixture-agent").first().waitFor();
    const staleLinks = stalePanel.getByText("Linked item", { exact: true });
    await staleLinks.last().waitFor();
    assert.equal(await stale.locator(`.react-flow__node[data-id="${fixture.itemId}"]`).count(), 0);
    await staleLinks.last().click();
    await stale.locator(`.react-flow__node.selected[data-id="${fixture.itemId}"]`).waitFor();
    assert.equal(await stalePanel.getByText("This linked item is not in the project.").count(), 0);
    const staleResolve = `**/api/creation/projects/${fixture.id}/assistant/canvas-links/resolve`;
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      if (body.target === `canvas:${fixture.itemId}`) {
        await route.fulfill({
          json: {
            target: body.target,
            turnId: body.turnId,
            status: "hidden",
            nodeId: fixture.itemId,
            assetId: null,
            projectId: null,
            kind: "text",
            action: "reveal",
            candidates: null,
          },
        });
        return;
      }
      await route.continue();
    });
    const staleMessages = stalePanel.locator(".cw-assistant-message.is-assistant");
    await staleLinks.last().click();
    const lastStaleMessage = staleMessages.last();
    const hiddenCard = lastStaleMessage.getByRole("group", { name: "Canvas link actions" });
    await hiddenCard.waitFor();
    assert.equal(
      await hiddenCard.getByRole("status").innerText(),
      "This link points to a hidden canvas item.",
    );
    assert.equal(await hiddenCard.getByRole("button", { name: "Show it on the canvas" }).count(), 1);
    assert.equal(await stale.locator(`.react-flow__node[data-id="${fixture.itemId}"]`).count(), 1);
    await stale.unroute(staleResolve);
    let releaseDelayed;
    const delayedGate = new Promise((resolve) => { releaseDelayed = resolve; });
    let delayedStarted;
    const delayedStartedPromise = new Promise((resolve) => { delayedStarted = resolve; });
    let raceCalls = 0;
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      if (body.target !== `canvas:${fixture.itemId}`) {
        await route.continue();
        return;
      }
      raceCalls++;
      if (raceCalls === 1) {
        delayedStarted();
        await delayedGate;
        await route.fulfill({
          json: {
            target: body.target,
            turnId: body.turnId,
            status: "ambiguous",
            nodeId: null,
            assetId: null,
            projectId: null,
            kind: null,
            action: null,
            candidates: [{ nodeId: fixture.itemId, assetId: null, kind: "text", title: "Delayed", hidden: false }],
          },
        });
        return;
      }
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "cross-project",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: fixture.destinationMissingId,
          kind: null,
          action: null,
          candidates: null,
        },
      });
    });
    const lastStaleLink = staleLinks.last();
    const lastCard = staleMessages.last().getByRole("group", { name: "Canvas link actions" });
    await lastStaleLink.click();
    await delayedStartedPromise;
    await lastStaleLink.click();
    await lastCard.getByRole("status").filter({
      hasText: `This link points to another project. · ${fixture.destinationMissingId}`,
    }).waitFor();
    releaseDelayed();
    await stale.evaluate(() => new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    ));
    assert.equal(
      await lastCard.getByRole("status").innerText(),
      `This link points to another project. · ${fixture.destinationMissingId}`,
    );
    assert.equal(await lastCard.getByRole("button", { name: "Open project" }).count(), 1);
    assert.equal(await lastCard.getByRole("button", { name: "Delayed" }).count(), 0);
    await stale.unroute(staleResolve);
    let releaseFocusRefresh;
    const focusRefreshGate = new Promise((resolve) => { releaseFocusRefresh = resolve; });
    let focusRefreshStarted;
    const focusRefreshStartedPromise = new Promise((resolve) => { focusRefreshStarted = resolve; });
    let focusRefreshCalls = 0;
    const staleCanvas = `**/api/creation/projects/${fixture.id}/canvas`;
    await stale.route(staleCanvas, async (route) => {
      focusRefreshCalls++;
      if (focusRefreshCalls === 1) {
        focusRefreshStarted();
        await focusRefreshGate;
      }
      await route.continue();
    });
    let focusRaceCalls = 0;
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      if (body.target !== `canvas:${fixture.itemId}`) {
        await route.continue();
        return;
      }
      focusRaceCalls++;
      if (focusRaceCalls === 1) {
        await route.fulfill({
          json: {
            target: body.target,
            turnId: body.turnId,
            status: "focused",
            nodeId: fixture.hiddenCopyId,
            assetId: null,
            projectId: null,
            kind: "text",
            action: "focus",
            candidates: null,
          },
        });
        return;
      }
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "cross-project",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: fixture.destinationMissingId,
          kind: null,
          action: null,
          candidates: null,
        },
      });
    });
    await lastStaleLink.click();
    await focusRefreshStartedPromise;
    await lastStaleLink.click();
    await lastCard.getByRole("status").filter({
      hasText: `This link points to another project. · ${fixture.destinationMissingId}`,
    }).waitFor();
    const releasedCanvasResponse = stale.waitForResponse((response) =>
      response.request().method() === "GET"
      && response.url().includes(`/api/creation/projects/${fixture.id}/canvas`),
    );
    releaseFocusRefresh();
    await releasedCanvasResponse;
    await stale.waitForTimeout(300);
    await stale.evaluate(() => new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    ));
    assert.equal(
      await stale.locator(`.react-flow__node.selected[data-id="${fixture.hiddenCopyId}"]`).count(),
      0,
      "a superseded click cannot focus its node",
    );
    assert.equal(await stale.locator(`.react-flow__node.selected[data-id="${fixture.itemId}"]`).count(), 1);
    assert.equal(
      await lastCard.getByRole("status").innerText(),
      `This link points to another project. · ${fixture.destinationMissingId}`,
    );
    await stale.unroute(staleResolve);
    await stale.unroute(staleCanvas);
    const crossReplyCount = await staleMessages.count();
    assert.ok(crossReplyCount >= 2);
    const earlierReply = staleMessages.nth(crossReplyCount - 2);
    const earlierLink = earlierReply.getByText("Linked item", { exact: true });
    await earlierLink.waitFor();
    const armCrossReply = (mode) => {
      let release;
      const gate = new Promise((resolve) => { release = resolve; });
      let markStarted;
      const startedPromise = new Promise((resolve) => { markStarted = resolve; });
      return { mode, gate, release, startedPromise, markStarted };
    };
    let pendingCrossReply = null;
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      if (body.target === "grouped-clip.mp4") {
        const pending = pendingCrossReply;
        assert.ok(pending, "the earlier reply resolves through the delayed gate");
        pending.markStarted();
        await pending.gate;
        await route.fulfill({
          json: pending.mode === "focus"
            ? {
                target: body.target,
                turnId: body.turnId,
                status: "focused",
                nodeId: fixture.itemId,
                assetId: null,
                projectId: null,
                kind: "text",
                action: "focus",
                candidates: null,
              }
            : {
                target: body.target,
                turnId: body.turnId,
                status: "ambiguous",
                nodeId: null,
                assetId: null,
                projectId: null,
                kind: null,
                action: null,
                candidates: [{
                  nodeId: fixture.itemId,
                  assetId: null,
                  kind: "text",
                  title: "Delayed earlier reply",
                  hidden: false,
                }],
              },
        });
        return;
      }
      if (body.target === `canvas:${fixture.itemId}`) {
        await route.fulfill({
          json: pendingCrossReply?.mode === "focus"
            ? {
                target: body.target,
                turnId: body.turnId,
                status: "focused",
                nodeId: fixture.groupedVideoId,
                assetId: null,
                projectId: null,
                kind: "text",
                action: "focus",
                candidates: null,
              }
            : {
                target: body.target,
                turnId: body.turnId,
                status: "cross-project",
                nodeId: fixture.itemId,
                assetId: null,
                projectId: fixture.destinationMissingId,
                kind: null,
                action: null,
                candidates: null,
              },
        });
        return;
      }
      await route.continue();
    });
    pendingCrossReply = armCrossReply("focus");
    await earlierLink.click();
    await pendingCrossReply.startedPromise;
    await lastStaleLink.click();
    await stale.locator(
      `.react-flow__node.selected[data-id="${fixture.groupedVideoId}"]`,
    ).waitFor();
    const firstEarlierResolved = stale.waitForResponse((response) =>
      response.url().includes(`/api/creation/projects/${fixture.id}/assistant/canvas-links/resolve`)
      && response.request().postDataJSON()?.target === "grouped-clip.mp4",
    );
    pendingCrossReply.release();
    await firstEarlierResolved;
    await stale.waitForTimeout(500);
    await stale.evaluate(() => new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    ));
    assert.equal(
      await stale.locator(`.react-flow__node.selected[data-id="${fixture.groupedVideoId}"]`).count(),
      1,
      "the later reply focus stays active after an earlier delayed resolve",
    );
    assert.equal(
      await stale.locator(`.react-flow__node.selected[data-id="${fixture.itemId}"]`).count(),
      0,
      "an earlier reply's delayed resolve cannot move the canvas back",
    );
    pendingCrossReply = armCrossReply("card");
    await earlierLink.click();
    await pendingCrossReply.startedPromise;
    await lastStaleLink.click();
    await lastCard.getByRole("status").filter({
      hasText: `This link points to another project. · ${fixture.destinationMissingId}`,
    }).waitFor();
    const secondEarlierResolved = stale.waitForResponse((response) =>
      response.url().includes(`/api/creation/projects/${fixture.id}/assistant/canvas-links/resolve`)
      && response.request().postDataJSON()?.target === "grouped-clip.mp4",
    );
    pendingCrossReply.release();
    await secondEarlierResolved;
    await stale.waitForTimeout(200);
    await stale.evaluate(() => new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    ));
    assert.equal(
      await earlierReply.getByRole("group", { name: "Canvas link actions" }).count(),
      0,
      "a superseded earlier reply cannot open an action card",
    );
    assert.equal(
      await stalePanel.getByRole("button", { name: "Delayed earlier reply" }).count(),
      0,
    );
    assert.equal(
      await lastCard.getByRole("status").innerText(),
      `This link points to another project. · ${fixture.destinationMissingId}`,
      "the later reply action card stays active after an earlier delayed resolve",
    );
    assert.equal(
      await lastCard.getByRole("button", { name: "Open project" }).count(),
      1,
    );
    assert.equal(
      await stale.locator(`.react-flow__node.selected[data-id="${fixture.groupedVideoId}"]`).count(),
      1,
    );
    assert.equal(
      await stale.locator(`.react-flow__node.selected[data-id="${fixture.itemId}"]`).count(),
      0,
    );
    await stale.unroute(staleResolve);
    stripped = false;
    await stale.goto(`${base}/projects/${fixture.id}?staleCandidate=1`);
    await stale.getByText("Saved on this device", { exact: true }).waitFor({ timeout: 30000 });
    if (!(await stale.locator(".cw-assistant-panel").first().isVisible())) {
      await stale.locator(".cw-chat-button").click();
    }
    const candidatePanel = stale.locator(".cw-assistant-panel:not([hidden])");
    await candidatePanel.waitFor();
    await candidatePanel.getByText("fixture-agent").first().waitFor();
    const candidateLinks = candidatePanel.getByText("Linked item", { exact: true });
    await candidateLinks.last().waitFor();
    assert.equal(await stale.locator(`.react-flow__node[data-id="${fixture.itemId}"]`).count(), 0);
    let candidateMode = "visible";
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      if (body.target !== `canvas:${fixture.itemId}`) {
        await route.continue();
        return;
      }
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "ambiguous",
          nodeId: null,
          assetId: null,
          projectId: null,
          kind: null,
          action: null,
          candidates: [{
            nodeId: fixture.itemId,
            assetId: null,
            kind: "text",
            title: candidateMode === "visible" ? "Stale candidate" : "Hidden candidate",
            hidden: candidateMode !== "visible",
          }],
        },
      });
    });
    await candidateLinks.last().click();
    const candidateCard = candidatePanel.locator(".cw-assistant-message.is-assistant").last()
      .getByRole("group", { name: "Canvas link actions" });
    await candidateCard.getByRole("button", { name: "Stale candidate" }).click();
    await stale.locator(`.react-flow__node.selected[data-id="${fixture.itemId}"]`).waitFor();
    assert.equal(await candidatePanel.getByText("This linked item is not in the project.").count(), 0);
    candidateMode = "hidden";
    await candidateLinks.last().click();
    await candidateCard.getByRole("button", { name: "Hidden candidate" }).click();
    await candidateCard.getByRole("status").filter({
      hasText: "This link points to a hidden canvas item.",
    }).waitFor();
    assert.equal(await candidateCard.getByRole("button", { name: "Show it on the canvas" }).count(), 1);
    assert.equal(await stale.locator(`.react-flow__node[data-id="${fixture.itemId}"]`).count(), 1);
    await stale.unroute(staleResolve);
    await stale.unroute(`**/api/creation/projects/${fixture.id}/open-canvas`);
    await stale.unroute(staleCanvas);
    await stale.goto(`${base}/projects/${fixture.id}?dirtyFocus=1`);
    await stale.locator(".react-flow__node").first().waitFor({ timeout: 30000 });
    if (await stale.getByRole("button", { name: "Edit in this window" }).count()) {
      await stale.getByRole("button", { name: "Edit in this window" }).click();
    }
    await stale.locator('.cw-workspace[data-edit-mode="edit"]').waitFor({ timeout: 30000 });
    await stale.getByText("Saved on this device", { exact: true }).waitFor();
    if (!(await stale.locator(".cw-assistant-panel").first().isVisible())) {
      await stale.locator(".cw-chat-button").click();
    }
    const dirtyPanel = stale.locator(".cw-assistant-panel:not([hidden])");
    await dirtyPanel.waitFor();
    await dirtyPanel.getByText("fixture-agent").first().waitFor();
    const dirtyLinks = dirtyPanel.getByText("Linked item", { exact: true });
    await dirtyLinks.last().waitFor();
    const dirtyNode = stale.locator(`.react-flow__node[data-id="${fixture.itemId}"]`);
    await dirtyNode.waitFor();
    const textContent = async () => {
      const snapshot = await call(`/api/creation/projects/${fixture.id}`);
      const item = snapshot.canvasItems.find((candidate) => candidate.id === fixture.itemId);
      const assetId = item.binding.materialOverride?.assetId ?? item.binding.objectRef?.assetId;
      const response = await fetch(
        `${api}/api/creation/projects/${fixture.id}/assets/${assetId}/content`,
        { headers },
      );
      assert.ok(response.ok, "text asset content should be readable");
      return response.text();
    };
    const firstDirtyText = "dirty focus first";
    const secondDirtyText = "dirty focus second";
    const dirtyPoint = await dirtyNode.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      for (const fx of [0.5, 0.75, 0.25, 0.9]) {
        for (const fy of [0.5, 0.25, 0.75]) {
          const x = rect.left + rect.width * fx;
          const y = rect.top + rect.height * fy;
          if (document.elementFromPoint(x, y)?.closest(".react-flow__node") === element)
            return { x, y };
        }
      }
      return null;
    });
    assert.ok(dirtyPoint, "dirty fixture node has a visible hit point");
    await stale.mouse.click(dirtyPoint.x, dirtyPoint.y);
    await stale.keyboard.press("Enter");
    const dirtyEditor = dirtyNode.locator(".cw-text-editor");
    await dirtyEditor.waitFor();
    await stale.waitForFunction(() => {
      const active = document.activeElement;
      return active instanceof HTMLElement && active.classList.contains("cw-text-editor");
    });
    await dirtyEditor.fill(firstDirtyText);
    await stale.waitForTimeout(150);
    let persistSeen = false;
    let releaseDirtyRefresh;
    const dirtyRefreshGate = new Promise((resolve) => { releaseDirtyRefresh = resolve; });
    let dirtyRefreshStarted;
    const dirtyRefreshStartedPromise = new Promise((resolve) => { dirtyRefreshStarted = resolve; });
    await stale.route(`**/api/creation/projects/${fixture.id}/commands`, async (route) => {
      const response = await route.fetch();
      if (route.request().method() === "POST") persistSeen = true;
      await route.fulfill({ response });
    });
    await stale.route(staleCanvas, async (route) => {
      if (route.request().method() !== "GET") {
        await route.continue();
        return;
      }
      if (persistSeen) {
        const persisted = await stale.evaluate(async ({ projectId, itemId, first }) => {
          const { workspaceProjection } = await import("/src/backend/workspace.ts");
          const node = workspaceProjection(projectId).baseline?.nodes.find(
            (candidate) => candidate.id === itemId,
          );
          return node?.data.text === first;
        }, { projectId: fixture.id, itemId: fixture.itemId, first: firstDirtyText });
        if (persisted) {
          persistSeen = false;
          dirtyRefreshStarted();
          await dirtyRefreshGate;
        }
      }
      await route.continue();
    });
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "focused",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: null,
          kind: "text",
          action: "focus",
          candidates: null,
        },
      });
    });
    await dirtyLinks.last().evaluate((element) => element.click());
    await Promise.race([
      dirtyRefreshStartedPromise,
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error("post-persist canvas refresh did not start")), 15000),
      ),
    ]);
    await dirtyEditor.fill(secondDirtyText);
    await stale.waitForTimeout(150);
    releaseDirtyRefresh();
    await stale.waitForTimeout(500);
    await dirtyEditor.press("Escape");
    await dirtyNode.locator(".cw-text-editor").waitFor({ state: "detached" });
    let dirtyEditPreserved = false;
    for (let attempt = 0; attempt < 80 && !dirtyEditPreserved; attempt++) {
      dirtyEditPreserved = (await textContent()) === secondDirtyText;
      if (!dirtyEditPreserved) await stale.waitForTimeout(100);
    }
    assert.equal(
      dirtyEditPreserved,
      true,
      "live focus must not overwrite a local edit made during its refresh",
    );
    if (evidence) await stale.screenshot({ path: `${evidence}/12b-dirty-focus-preserved-en.png` });
    const dragDirtyNode = async (dx, dy) => {
      const point = await dirtyNode.evaluate((element) => {
        const rect = element.getBoundingClientRect();
        for (const fx of [0.5, 0.75, 0.25, 0.9]) {
          for (const fy of [0.5, 0.25, 0.75]) {
            const x = rect.left + rect.width * fx;
            const y = rect.top + rect.height * fy;
            if (document.elementFromPoint(x, y)?.closest(".react-flow__node") === element)
              return { x, y };
          }
        }
        return null;
      });
      assert.ok(point, "dirty fixture node has a visible hit point");
      await stale.mouse.move(point.x, point.y);
      await stale.mouse.down();
      await stale.mouse.move(point.x + dx, point.y + dy, { steps: 6 });
      await stale.mouse.up();
      await stale.evaluate(() => new Promise((resolve) => requestAnimationFrame(resolve)));
    };
    const dirtyCard = dirtyPanel.locator(".cw-assistant-message.is-assistant").last()
      .getByRole("group", { name: "Canvas link actions" });
    await stale.unroute(`**/api/creation/projects/${fixture.id}/commands`);
    await stale.route(`**/api/creation/projects/${fixture.id}/commands`, (route) =>
      route.request().method() === "POST"
        ? route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ error: "persist unavailable" }),
        })
        : route.continue(),
    );
    await dragDirtyNode(70, 45);
    await dirtyLinks.last().evaluate((element) => element.click());
    await dirtyCard.getByRole("status").filter({
      hasText: "Could not resolve this link. Try again.",
    }).waitFor();
    if (evidence) await stale.screenshot({ path: `${evidence}/13-persist-unavailable-en.png` });
    await stale.unroute(staleResolve);
    await stale.unroute(staleCanvas);
    await stale.unroute(`**/api/creation/projects/${fixture.id}/commands`);
    let releaseResolveFailure;
    const resolveFailureGate = new Promise((resolve) => { releaseResolveFailure = resolve; });
    let resolveFailureStarted;
    const resolveFailureStartedPromise = new Promise((resolve) => { resolveFailureStarted = resolve; });
    await stale.route(staleResolve, async (route) => {
      resolveFailureStarted();
      await resolveFailureGate;
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ error: "resolve unavailable" }),
      });
    });
    await dirtyLinks.last().evaluate((element) => element.click());
    await resolveFailureStartedPromise;
    assert.equal(await dirtyCard.count(), 0, "a new click clears a persist failure notice");
    releaseResolveFailure();
    await dirtyCard.getByRole("status").filter({
      hasText: "Could not resolve this link. Try again.",
    }).waitFor();
    if (evidence) await stale.screenshot({ path: `${evidence}/14-resolve-unavailable-en.png` });
    await stale.unroute(staleResolve);
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "focused",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: null,
          kind: "text",
          action: "focus",
          candidates: null,
        },
      });
    });
    let releaseFocusFailure;
    const focusFailureGate = new Promise((resolve) => { releaseFocusFailure = resolve; });
    let focusFailureStarted;
    const focusFailureStartedPromise = new Promise((resolve) => { focusFailureStarted = resolve; });
    await stale.route(staleCanvas, async (route) => {
      if (route.request().method() !== "GET") {
        await route.continue();
        return;
      }
      focusFailureStarted();
      await focusFailureGate;
      await route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ error: "focus unavailable" }),
      });
    });
    await dirtyLinks.last().evaluate((element) => element.click());
    await focusFailureStartedPromise;
    assert.equal(await dirtyCard.count(), 0, "a new click clears the previous notice");
    releaseFocusFailure();
    await dirtyCard.getByRole("status").filter({
      hasText: "Could not resolve this link. Try again.",
    }).waitFor();
    if (evidence) await stale.screenshot({ path: `${evidence}/15-focus-unavailable-en.png` });
    await stale.unroute(staleResolve);
    await stale.unroute(staleCanvas);
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "ambiguous",
          nodeId: null,
          assetId: null,
          projectId: null,
          kind: null,
          action: null,
          candidates: [{
            nodeId: fixture.itemId,
            assetId: null,
            kind: "text",
            title: "Failure candidate",
            hidden: false,
          }],
        },
      });
    });
    await dirtyLinks.last().evaluate((element) => element.click());
    await dirtyCard.getByRole("button", { name: "Failure candidate" }).waitFor();
    await stale.route(staleCanvas, (route) => route.fulfill({
      status: 500,
      contentType: "application/json",
      body: JSON.stringify({ error: "candidate focus unavailable" }),
    }));
    await dirtyCard.getByRole("button", { name: "Failure candidate" }).click();
    await dirtyCard.getByRole("status").filter({
      hasText: "Could not resolve this link. Try again.",
    }).waitFor();
    if (evidence) await stale.screenshot({ path: `${evidence}/16-candidate-unavailable-en.png` });
    await stale.unroute(staleResolve);
    await stale.unroute(staleCanvas);
    const injectHiddenEdit = (id) => stale.evaluate((id) => {
      const root = document.querySelector(".cw-workspace");
      const key = Object.keys(root).find((name) => name.startsWith("__reactFiber$"));
      let runtime = null;
      for (let fiber = root[key]; fiber && !runtime; fiber = fiber.return) {
        let hook = fiber.memoizedState;
        while (hook) {
          const state = hook.memoizedState;
          if (state && typeof state === "object" && state.current &&
              typeof state.current === "object" && "historyRef" in state.current) {
            runtime = state.current;
            break;
          }
          hook = hook.next;
        }
      }
      if (!runtime) throw new Error("workspace runtime unavailable");
      const current = runtime.historyRef.current.present;
      const source = current.hiddenNodes?.[0] ?? current.nodes.find((node) => node.type === "text") ?? current.nodes[0];
      const node = {
        ...structuredClone(source),
        id,
        parentId: undefined,
        data: { ...structuredClone(source.data), title: "Unsaved hidden", text: "edited hidden text" },
      };
      runtime.setHistory((history) => ({
        ...history,
        present: {
          ...history.present,
          hiddenNodes: [...(history.present.hiddenNodes ?? []), node],
        },
        transaction: history.transaction ?? history.present,
      }));
    }, id);
    const hiddenEdits = () => stale.evaluate(() => {
      const root = document.querySelector(".cw-workspace");
      const key = Object.keys(root).find((name) => name.startsWith("__reactFiber$"));
      let runtime = null;
      for (let fiber = root[key]; fiber && !runtime; fiber = fiber.return) {
        let hook = fiber.memoizedState;
        while (hook) {
          const state = hook.memoizedState;
          if (state && typeof state === "object" && state.current &&
              typeof state.current === "object" && "historyRef" in state.current) {
            runtime = state.current;
            break;
          }
          hook = hook.next;
        }
      }
      if (!runtime) throw new Error("workspace runtime unavailable");
      return (runtime.historyRef.current.present.hiddenNodes ?? []).map((node) => ({
        id: node.id,
        title: node.data.title,
      }));
    });
    const waitHiddenEdit = async (id) => {
      for (let attempt = 0; attempt < 80; attempt++) {
        const hidden = await hiddenEdits();
        if (hidden.some((node) => node.id === id)) return hidden;
        await stale.waitForTimeout(100);
      }
      throw new Error(`hidden edit ${id} was not preserved`);
    };
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "focused",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: null,
          kind: "text",
          action: "focus",
          candidates: null,
        },
      });
    });
    const hiddenFocusId = crypto.randomUUID();
    await injectHiddenEdit(hiddenFocusId);
    await stale.waitForTimeout(100);
    await dirtyLinks.last().evaluate((element) => element.click());
    await waitHiddenEdit(hiddenFocusId);
    let hiddenPersisted = false;
    for (let attempt = 0; attempt < 80 && !hiddenPersisted; attempt++) {
      const snapshot = await call(`/api/creation/projects/${fixture.id}`);
      hiddenPersisted = snapshot.canvasItems.some(
        (item) => item.id === hiddenFocusId && item.visible === false && item.title === "Unsaved hidden",
      );
      if (!hiddenPersisted) await stale.waitForTimeout(100);
    }
    assert.equal(hiddenPersisted, true, "unsaved hidden-node edit must survive link focus and persist");
    await stale.unroute(staleResolve);
    await stale.route(staleResolve, async (route) => {
      const body = route.request().postDataJSON();
      await route.fulfill({
        json: {
          target: body.target,
          turnId: body.turnId,
          status: "hidden",
          nodeId: fixture.itemId,
          assetId: null,
          projectId: null,
          kind: "text",
          action: "reveal",
          candidates: null,
        },
      });
    });
    await dirtyLinks.last().evaluate((element) => element.click());
    const revealCard = dirtyPanel.locator(".cw-assistant-message.is-assistant").last()
      .getByRole("group", { name: "Canvas link actions" });
    await revealCard.getByRole("button", { name: "Show it on the canvas" }).waitFor();
    const hiddenRevealId = crypto.randomUUID();
    let releaseRevealRefresh;
    const revealRefreshGate = new Promise((resolve) => { releaseRevealRefresh = resolve; });
    let revealRefreshStarted;
    const revealRefreshStartedPromise = new Promise((resolve) => { revealRefreshStarted = resolve; });
    let gatedRevealRefresh = false;
    await stale.route(staleCanvas, async (route) => {
      if (route.request().method() !== "GET") {
        await route.continue();
        return;
      }
      if (!gatedRevealRefresh) {
        gatedRevealRefresh = true;
        revealRefreshStarted();
        await revealRefreshGate;
      }
      await route.continue();
    });
    await revealCard.getByRole("button", { name: "Show it on the canvas" }).click();
    await revealRefreshStartedPromise;
    await injectHiddenEdit(hiddenRevealId);
    await stale.waitForTimeout(100);
    releaseRevealRefresh();
    await waitHiddenEdit(hiddenRevealId);
    await stale.unroute(staleResolve);
    await stale.unroute(staleCanvas);
  } finally {
    await stale.evaluate(async () => {
      const { releaseBackendProject } = await import("/src/backend/projects.ts");
      await releaseBackendProject();
    });
    await stale.close();
  }

  const narrow = await browser.newPage({ locale: "en-US", viewport: { width: 640, height: 800 } });
  narrow.setDefaultTimeout(20000);
  narrow.on("pageerror", (error) => errors.push(error.message));
  let preview;
  try {
    await narrow.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
      localStorage.setItem("opendirector.workspaceMode.v1", "agent");
    });
    await stubRuntime(narrow);
    await narrow.goto(`${base}/projects/${narrowProject.id}`);
    await narrow.getByText("Saved on this device", { exact: true }).waitFor({ state: "attached" });
    await narrow.locator('.cw-workspace[data-workspace-mode="agent"]').waitFor();
    if (!(await narrow.locator(".cw-assistant-panel").first().isVisible())) {
      await narrow.locator(".cw-chat-button").click();
    }
    const narrowPanel = narrow.locator(".cw-assistant-panel:not([hidden])");
    await narrowPanel.waitFor();
    await narrowPanel.getByText("fixture-agent").first().waitFor();
    const narrowLinksBefore = await narrowPanel.locator(".cw-chat-markdown a").count();
    await narrowPanel.locator("[contenteditable=true]").first().fill("Canvas link: notes.md");
    await narrowPanel.getByRole("button", { name: "Send message" }).click();
    await narrow.waitForFunction(
      (count) => document.querySelectorAll(".cw-assistant-panel .cw-chat-markdown a").length > count,
      narrowLinksBefore,
    );
    await narrowPanel.getByText("Linked item", { exact: true }).last().click();
    await narrow.locator(`.react-flow__node.selected[data-id="${narrowProject.itemId}"]`).waitFor();
    await narrow.locator('.cw-workspace[data-workspace-mode="canvas"][data-canvas-visible="true"]').waitFor();
    await narrow.locator(".cw-assistant-panel").first().waitFor({ state: "hidden" });
    assert.equal(await narrow.locator(".cw-assistant-panel").first().isVisible(), false);
    if (evidence) await narrow.screenshot({ path: `${evidence}/11-narrow-en.png` });

    await narrow.locator(".cw-chat-button").click();
    await narrowPanel.waitFor();
    const previewLinksBefore = await narrowPanel.locator(".cw-chat-markdown a").count();
    await narrowPanel.locator("[contenteditable=true]").first().fill("Canvas link: preview-draft.md");
    await narrowPanel.getByRole("button", { name: "Send message" }).click();
    await narrow.waitForFunction(
      (count) => document.querySelectorAll(".cw-assistant-panel .cw-chat-markdown a").length > count,
      previewLinksBefore,
    );
    await narrow.evaluate(async ({ projectId, itemId }) => {
      const { creationClient, objectVersion } = await import("/src/backend/creationClient.ts");
      const client = creationClient(projectId);
      await client.refresh();
      const item = client.snapshot.canvasItems.find((candidate) => candidate.id === itemId);
      await client.command("canvas.hide", { itemId }, [objectVersion("canvas_item", item)]);
    }, { projectId: narrowProject.id, itemId: narrowProject.itemId });
    await narrow.waitForFunction(
      (id) => document.querySelectorAll(`.react-flow__node[data-id="${id}"]`).length === 0,
      narrowProject.itemId,
    );

    preview = await browser.newPage({ locale: "en-US", viewport: { width: 1600, height: 1000 } });
    preview.setDefaultTimeout(20000);
    preview.on("pageerror", (error) => errors.push(error.message));
    await preview.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
      localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
    });
    await stubRuntime(preview);
    await preview.goto(`${base}/projects/${narrowProject.id}?focus=${narrowProject.itemId}`);
    await preview.locator(".cw-save-status").getByText("Preview mode", { exact: true }).waitFor();
    await preview.locator('.cw-workspace[data-edit-mode="preview"]').waitFor();
    await preview.locator(".cw-toast").filter({ hasText: "Preview mode" }).first().waitFor();
    assert.equal(await preview.locator(`.react-flow__node[data-id="${narrowProject.itemId}"]`).count(), 0);
    if (!(await preview.locator(".cw-assistant-panel").first().isVisible())) {
      await preview.locator(".cw-chat-button").click();
    }
    const previewPanel = preview.locator(".cw-assistant-panel:not([hidden])");
    await previewPanel.waitFor();
    await previewPanel.getByText("fixture-agent").first().waitFor();
    const previewLinks = previewPanel.getByText("Linked item", { exact: true });
    await previewLinks.last().waitFor();
    assert.equal(await previewLinks.count(), 2);
    await previewLinks.first().click();
    const previewActions = previewPanel.getByRole("group", { name: "Canvas link actions" });
    await previewActions.waitFor();
    assert.equal(
      await previewActions.getByRole("status").innerText(),
      "This link points to a hidden canvas item.",
    );
    const revealToasts = await preview.locator(".cw-toast").count();
    await previewActions.getByRole("button", { name: "Show it on the canvas" }).click();
    await preview.waitForFunction((count) => document.querySelectorAll(".cw-toast").length > count, revealToasts);
    assert.ok((await preview.locator(".cw-toast").last().innerText()).includes("Preview mode"));
    assert.equal(await preview.locator(`.react-flow__node[data-id="${narrowProject.itemId}"]`).count(), 0);
    await previewLinks.last().click();
    await previewActions.waitFor();
    assert.equal(
      await previewActions.getByRole("status").innerText(),
      "This item is not on the canvas yet.",
    );
    const previewItemsBefore = (await call(`/api/creation/projects/${narrowProject.id}`)).canvasItems.length;
    const materializeToasts = await preview.locator(".cw-toast").count();
    await previewActions.getByRole("button", { name: "Add it to the canvas" }).click();
    await preview.waitForFunction((count) => document.querySelectorAll(".cw-toast").length > count, materializeToasts);
    assert.ok((await preview.locator(".cw-toast").last().innerText()).includes("Preview mode"));
    assert.equal(
      (await call(`/api/creation/projects/${narrowProject.id}`)).canvasItems.length,
      previewItemsBefore,
    );
    if (evidence) await preview.screenshot({ path: `${evidence}/12-preview-en.png` });
  } finally {
    if (preview) await preview.close();
    await narrow.close();
  }

  const desktop = await browser.newPage({ locale: "en-US", viewport: { width: 1600, height: 1000 } });
  desktop.setDefaultTimeout(20000);
  desktop.on("pageerror", (error) => errors.push(error.message));
  try {
    await desktop.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
      localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
      window.opendirectorDesktop = {
        registerSession() {},
        setLocale() {},
        setExporting() {},
        onMigrationDone() { return () => {}; },
        showMore() {},
      };
    });
    await stubRuntime(desktop);
    await desktop.route(bootstrap, (route) =>
      route.fulfill({ contentType: "text/html", body: "<html><body></body></html>" }),
    );
    await desktop.goto(base + "/");
    const desktopFixture = await desktop.evaluate(async () => {
      const { createDocument, createNode } = await import("/src/features/providers/model.ts");
      const { importWorkspaceDocument } = await import("/src/backend/workspace.ts");
      const { releaseBackendProject } = await import("/src/backend/projects.ts");
      const first = createNode("text", { x: 120, y: 140 }, { title: "Desktop note" });
      const saved = await importWorkspaceDocument({
        ...createDocument("Desktop links"),
        nodes: [first],
        hiddenNodes: [],
        edges: [],
      });
      await releaseBackendProject();
      return { id: saved.id, itemId: first.id, position: first.position };
    });
    await desktop.unroute(bootstrap);
    await desktop.goto(`${base}/ai-tool/ai-canvas/${desktopFixture.id}?creation=unified`);
    await desktop.getByText("Saved on this device", { exact: true }).waitFor();
    const desktopPanel = desktop.locator(".cw-assistant-panel:not([hidden])");
    if (!(await desktop.locator(".cw-assistant-panel").first().isVisible())) {
      await desktop.locator(".cw-chat-button").click();
    }
    await desktopPanel.waitFor();
    await desktopPanel.getByText("fixture-agent").first().waitFor();
    const desktopComposer = desktopPanel.locator("[contenteditable=true]").first();
    const desktopLinksBefore = await desktopPanel.locator(".cw-chat-markdown a").count();
    await desktopComposer.fill(`Canvas link: ${crossProject}`);
    await desktopPanel.getByRole("button", { name: "Send message" }).click();
    await desktop.waitForFunction(
      (count) => document.querySelectorAll(".cw-assistant-panel .cw-chat-markdown a").length > count,
      desktopLinksBefore,
    );
    await desktopPanel.getByText("Linked item", { exact: true }).last().click();
    const desktopActions = desktopPanel.getByRole("group", { name: "Canvas link actions" }).last();
    await desktopActions.waitFor();
    let releaseDraft;
    const draftGate = new Promise((resolve) => { releaseDraft = resolve; });
    let draftStarted;
    const draftStartedPromise = new Promise((resolve) => { draftStarted = resolve; });
    await desktop.route(`**/assistant/draft`, async (route) => {
      draftStarted();
      await draftGate;
      await route.continue();
    });
    const desktopBox = await desktop.locator(`.react-flow__node[data-id="${desktopFixture.itemId}"]`).boundingBox();
    assert.ok(desktopBox, "desktop fixture node is visible");
    await desktop.mouse.move(desktopBox.x + desktopBox.width / 2, desktopBox.y + desktopBox.height / 2);
    await desktop.mouse.down();
    await desktop.mouse.move(desktopBox.x + desktopBox.width / 2 + 120, desktopBox.y + desktopBox.height / 2 + 70, { steps: 6 });
    await desktop.mouse.up();
    await desktopComposer.fill("Pending desktop draft");
    await desktopActions.getByRole("button", { name: "Open project" }).click();
    let stayedOnSource = false;
    try {
      await Promise.race([
        draftStartedPromise,
        new Promise((_, reject) =>
          setTimeout(() => reject(new Error("chat draft was not flushed")), 5000),
        ),
      ]);
      await desktop.waitForFunction(
        () => document.querySelector(".cw-workspace")?.inert === true,
      );
      stayedOnSource = desktop.url().includes(desktopFixture.id);
    } finally {
      releaseDraft();
    }
    assert.ok(
      stayedOnSource,
      "desktop navigation waits for the pending chat draft save",
    );
    await desktop.waitForURL(new RegExp(`/projects/${fixture.destinationId}(?:$|[?#])`));
    await desktop.getByText("Saved on this device", { exact: true }).waitFor();
    await desktop.locator(`.react-flow__node.selected[data-id="${fixture.destinationItemId}"]`).waitFor();
    assert.equal(new URL(desktop.url()).searchParams.get("focus"), null);
    const sourceItem = (await call(`/api/creation/projects/${desktopFixture.id}`)).canvasItems.find(
      (candidate) => candidate.id === desktopFixture.itemId,
    );
    assert.notDeepEqual(sourceItem.position, desktopFixture.position);
    if (evidence) await desktop.screenshot({ path: `${evidence}/10-desktop-open-project-en.png` });
  } finally {
    await desktop.close();
  }

  assert.deepEqual(errors, [], "the flow must not raise page errors");
  const chinese = await browser.newPage({ locale: "zh-CN", viewport: { width: 1600, height: 1000 } });
  try {
    await chinese.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "zh-CN");
      localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
    });
    chinese.setDefaultTimeout(20000);
    await chinese.goto(`${base}/ai-tool/ai-canvas/${chineseProject}?creation=unified`);
    await chinese.getByText("已保存到本机", { exact: true }).waitFor();
    if (!(await chinese.locator(".cw-assistant-panel").first().isVisible())) {
      await chinese.locator(".cw-chat-button").click();
    }
    const chinesePanel = chinese.locator(".cw-assistant-panel:not([hidden])");
    await chinesePanel.waitFor();
    await chinesePanel.getByText("fixture-agent").first().waitFor();
    const chineseComposer = chinesePanel.locator("[contenteditable=true]").first();
    await chineseComposer.fill("Canvas link: notes.md");
    await chinesePanel.getByRole("button", { name: "发送消息" }).click();
    await chinese.locator(".cw-chat-markdown a").last().waitFor();
    await chinese.getByText("Linked item", { exact: true }).last().click();
    const chineseActions = chinesePanel.getByRole("group", { name: "画布链接操作" });
    await chineseActions.waitFor();
    assert.equal(await chineseActions.getByRole("status").innerText(), "该链接匹配多个画布对象。");
    assert.equal(await chineseActions.getByRole("button").count(), 2);
    if (evidence) await chinese.screenshot({ path: `${evidence}/06-ambiguous-zh-CN.png` });
    await chinese.route(
      `**/api/creation/projects/${chineseProject}/assistant/canvas-links/resolve`,
      (route) => route.fulfill({
        status: 500,
        contentType: "application/json",
        body: JSON.stringify({ error: "resolve unavailable" }),
      }),
    );
    await chinese.getByText("Linked item", { exact: true }).last().click();
    await chineseActions.getByRole("status").filter({
      hasText: "无法解析此链接，请重试。",
    }).waitFor();
    if (evidence) await chinese.screenshot({ path: `${evidence}/06b-resolve-unavailable-zh-CN.png` });
  } finally {
    await chinese.close();
  }

  const surface = await browser.newPage({ locale: "en-US", viewport: { width: 1600, height: 1000 } });
  surface.setDefaultTimeout(20000);
  surface.on("pageerror", (error) => errors.push(error.message));
  try {
    await stubRuntime(surface);
    await surface.route(
      (url) => url.pathname === "/api/model-configs",
      (route) => route.fulfill({ json: [] }),
    );
    await surface.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "chat-ready");
      localStorage.setItem("opendirector.locale.v1", "en-US");
      localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
    });
    await surface.goto(`${base}/projects/${fixture.id}?surfaceRefusal=1`);
    await surface.locator(".react-flow__node").first().waitFor();
    if (await surface.getByRole("button", { name: "Edit in this window" }).count()) {
      await surface.getByRole("button", { name: "Edit in this window" }).click();
    }
    await surface.locator('.cw-workspace[data-edit-mode="edit"]').waitFor();
    await surface.locator('[data-testid="workspace-mode-agent"]').click();
    const surfacePanel = surface.locator(".cw-assistant-panel:not([hidden])");
    await surfacePanel.waitFor();
    await surfacePanel.getByText("fixture-agent").first().waitFor();
    const surfaceLinks = surfacePanel.getByText("Linked item", { exact: true });
    await surfaceLinks.last().waitFor();
    await surface.route(
      `**/api/creation/projects/${fixture.id}/assistant/canvas-links/resolve`,
      async (route) => {
        const body = route.request().postDataJSON();
        await route.fulfill({
          json: {
            target: body.target,
            turnId: body.turnId,
            status: "focused",
            nodeId: fixture.itemId,
            assetId: null,
            projectId: null,
            kind: "text",
            action: "focus",
            candidates: null,
          },
        });
      },
    );
    const surfaceCard = surfacePanel.locator(".cw-assistant-message.is-assistant").last()
      .getByRole("group", { name: "Canvas link actions" });
    await surfaceLinks.last().evaluate((element) => element.click());
    await surface.waitForTimeout(500);
    assert.equal(await surfaceCard.count(), 0, "the first live focus waits for first-model setup");
    await surfaceLinks.last().evaluate((element) => element.click());
    await surfaceCard.getByRole("status").filter({
      hasText: "Could not resolve this link. Try again.",
    }).waitFor();
  } finally {
    await surface.close();
  }
} finally {
  await browser.close();
}
