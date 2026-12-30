import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const headers = { "X-OpenDirector-Request": "1" };
async function read(path) {
  const response = await fetch(base + "/api/" + path, { headers });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}
assert.equal((await read("creation-test-health")).isolated, true);
const browser = await launchBrowser();
const context = await browser.newContext({ locale: "zh-CN", viewport: { width: 1440, height: 900 } });
const page = await context.newPage();
const failures = [];
const creates = [];
const opens = [];
const sends = [];
const home = page.locator(".od-home");
const input = home.locator("textarea");
const composer = page.locator('#canvas-assistant [role="textbox"][contenteditable="true"]');
const projects = "creation/projects";
page.on("pageerror", error => failures.push(error.message));
page.on("request", request => {
  if (request.method() !== "POST") return;
  const path = new URL(request.url()).pathname;
  if (path.endsWith("/commands") && request.postDataJSON().type === "project.create")
    creates.push(request.postDataJSON().projectId);
  if (path.endsWith("/open-canvas")) opens.push(path);
  if (path.includes("/assistant/")) sends.push(path);
});
async function checkDraft(id, text) {
  await page.waitForURL(base + "/projects/" + id);
  await page.locator('[data-workspace-mode="canvas"][data-chat-dock="right"]').waitFor();
  await composer.waitFor();
  await page.waitForFunction(text => document.querySelector('#canvas-assistant [contenteditable="true"]')
    ?.innerText.includes(text), text);
  const saved = await read(projects + "/" + id + "/assistant");
  assert.equal(saved.draft, text);
  assert.deepEqual(saved.messages, []);
}

const create = home.locator(".od-home-create");
const blank = home.locator(".od-home-blank");
const layoutKey = "opendirector.assistant-layout.v1";
const layout = () => page.evaluate(key => JSON.parse(localStorage.getItem(key)), layoutKey);
const brief = "为冷萃咖啡拍一支 15 秒的夏日广告。";

async function checkHover() {
  await input.fill(brief);
  for (const theme of ["light", "dark"]) {
    await page.evaluate(theme => document.documentElement.dataset.theme = theme, theme);
    await input.hover();
    const colors = () => create.evaluate(button => {
      const style = getComputedStyle(button);
      return [style.backgroundColor, style.color];
    });
    const normal = await colors();
    await create.hover();
    assert.deepEqual(await colors(), normal, theme + " Create hover");
  }
}

async function checkAdmission(button, text, carry = false) {
  await page.evaluate(() => {
    localStorage.setItem("opendirector.modelSetup.v1", "chat-ready");
    localStorage.setItem("opendirector.workspaceMode.v1", "agent");
  });
  const languageOnly = async route => {
    const response = await route.fetch();
    const models = (await response.json()).filter(model => model.kind === "agent");
    assert.ok(models.length);
    await route.fulfill({ response, json: models });
  };
  const catalog = /\/api\/model-configs$/;
  await page.route(catalog, languageOnly);
  await input.fill(brief);
  const prior = creates.length;
  if (carry) await home.locator(".od-home-modes button").last().click();
  await button.click();
  const notice = page.locator("#settings-dialog .cw-settings-notice").filter({ hasText: "首次进入画布" });
  const back = notice.getByRole("button", { name: "回到对话" });
  await back.waitFor({ timeout: 10000 });
  assert.ok(await notice.getByRole("button", { name: "进入画布" }).isDisabled());
  await back.click();
  await page.locator('[data-workspace-mode="agent"]').waitFor();
  assert.equal(await page.evaluate(() => localStorage.getItem("opendirector.modelSetup.v1")), "chat-ready");
  await composer.waitFor();
  if (text) await composer.filter({ hasText: text }).waitFor();
  if (carry) await checkReadOnlyResume(creates.at(-1));
  await page.getByTestId("workspace-mode-canvas").click();
  await back.click();
  await page.unroute(catalog, languageOnly);
  assert.equal(creates.length, prior + 1);
  const saved = await read(projects + "/" + creates.at(-1) + "/assistant");
  assert.equal(saved.draft, text);
  assert.deepEqual(saved.messages, []);
  await page.locator(".cw-home").click();
  await input.waitFor();
  assert.equal(await input.inputValue(), text ? "" : brief);
}

async function waitForProject(path, matches) {
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    const project = await read(path);
    if (matches(project)) return project;
    await page.waitForTimeout(100);
  }
  throw new Error("Timed out waiting for persisted project state at " + path);
}

async function checkReference(path, item, text) {
  const asset = item.binding.role === "generation" ? item.binding.materialOverride : item.binding.objectRef;
  assert.equal(asset.kind, "text");
  const verify = async () => {
    const status = await read(path + "/canvas/" + item.id + "/status");
    assert.deepEqual(status.referenceSources.pinned.source, asset);
    assert.equal(await read(path + "/assets/" + asset.assetId + "/text"), text);
    const { snapshot, edges } = await read(path + "/canvas");
    const ref = snapshot.references.find(r => r.active && r.source.id === item.id);
    assert.ok(ref, "Expected a persisted reference to the text node");
    assert.equal(ref.binding, "follow_current");
    assert.ok(snapshot.generationSpecs.find(s => s.id === ref.targetSpecId)
      .promptContent.some(part => part.referenceId === ref.id));
    assert.equal(edges.find(edge => edge.referenceId === ref.id)?.state, "pending");
  };
  await page.locator('.cw-rail [data-node-kind="image"]').click();
  const prompt = page.getByRole("textbox", { name: "生成提示词", exact: true });
  await prompt.fill("根据脚本绘制开场画面 @");
  const picker = page.getByRole("dialog", { name: "引用项目资产" });
  await picker.getByRole("option").first().click();
  const token = prompt.locator("[data-reference]");
  assert.equal(JSON.parse(await token.getAttribute("data-reference")).nodeId, item.id);
  await waitForProject(path, project => project.references.some(r => r.active && r.source.id === item.id));
  await verify();
  await page.reload();
  await page.locator(".react-flow__node-image").click();
  assert.equal(JSON.parse(await token.getAttribute("data-reference")).nodeId, item.id);
  await verify();
}

async function checkTextWriteRecovery() {
  const writes = [];
  const intercept = async route => {
    const command = route.request().postDataJSON();
    if (command.type !== "asset.writeText") return route.continue();
    writes.push(command.commandId);
    if (writes.length > 1) return route.continue();
    const response = await route.fetch();
    assert.ok(response.ok());
    await route.fulfill({ status: 503, json: { detail: "Lost response" } });
  };
  await page.route("**/commands", intercept);
  await page.route("**/receipts/*", route => route.fulfill({ status: 503, json: {} }));
  await home.locator(".od-home-modes button").last().click();
  await input.fill(brief);
  await create.click();
  await home.getByRole("alert").waitFor();
  const id = creates.at(-1);
  const path = projects + "/" + id;
  const partial = await read(path);
  assert.equal(partial.assets.length, 1);
  assert.equal(partial.canvasItems.length, 0);
  await page.unroute("**/receipts/*");
  await page.reload();
  await home.getByRole("button", { name: "重试" }).click();
  await page.waitForURL(base + "/projects/" + id);
  await page.locator(".cw-text-display").filter({ hasText: brief }).waitFor();
  await page.unroute("**/commands", intercept);
  assert.equal(writes.length, 2);
  assert.equal(writes[0], writes[1]);
  const saved = await read(path);
  assert.equal(saved.assets.length, 1);
  assert.equal(saved.canvasItems.length, 1);
  assert.equal(saved.canvasItems[0].binding.objectRef.assetId, partial.assets[0].id);
  await checkReference(path, saved.canvasItems[0], brief);
  await page.locator(".cw-home").click();
  await input.waitFor();
}

async function checkReadOnlyResume(id) {
  const preview = await context.newPage();
  try {
    await preview.goto(base + "/?home");
    await preview.locator(".od-home-side .od-home-canvases").click();
    await preview.locator('.od-home-project[data-project-id="' + id + '"] .od-library-open').click();
    const canvas = preview.locator('[data-edit-mode="preview"][data-workspace-mode="canvas"]');
    await canvas.waitFor();
    await canvas.locator(".cw-text-display").filter({ hasText: brief }).waitFor();
    const progress = () => preview.evaluate(() => localStorage.getItem("opendirector.modelSetup.v1"));
    assert.equal(await progress(), "chat-ready");
    await preview.getByTestId("workspace-mode-agent").click();
    await preview.locator('[data-workspace-mode="agent"]').waitFor();
    await preview.getByTestId("workspace-mode-canvas").click();
    await canvas.waitFor();
    assert.equal(await progress(), "chat-ready");
  } finally {
    await preview.close();
  }
}

async function checkCanvasCovers(id) {
  const opened = opens.length;
  const card = projectId => home.locator(`.od-canvas-start-project[data-project-id="${projectId}"]`);
  await home.locator(".od-home-modes button").first().click();
  const sample = await home.locator(".od-home-example img").first().evaluate(img => img.src);
  const poster = await page.request.get(sample);
  await page.route(`**/projects/${id}/cover`, route => route.fulfill({ response: poster }), { times: 1 });
  await home.locator(".od-home-modes button").last().click();
  const cover = card(id).locator(".od-canvas-cover");
  await cover.waitFor();
  await cover.evaluate(img => img.decode());
  await home.locator(".od-home-modes button").first().click();
  const empty = page.waitForResponse(response => response.url().endsWith(`/projects/${id}/cover`));
  await home.locator(".od-home-modes button").last().click();
  assert.equal((await empty).status(), 204);
  assert.equal(await cover.count(), 0);
  await home.locator(".od-home-modes button").first().click();
  await page.route(`**/projects/${id}/cover`, route => route.fulfill({ status: 503 }), { times: 1 });
  const unavailable = page.waitForResponse(response => response.url().endsWith(`/projects/${id}/cover`));
  await home.locator(".od-home-modes button").last().click();
  assert.equal((await unavailable).status(), 503);
  await card(id).locator(".od-canvas-art > svg").waitFor();
  assert.equal(opens.length, opened);
  await card(id).click();
  await page.waitForURL(base + "/projects/" + id);
  await page.locator(".cw-home").click();
  await input.waitFor();
}

async function checkCanvasEntry() {
  const modes = home.locator(".od-home-modes button");
  const canvases = home.locator(".od-home-side .od-home-canvases");
  const text = brief + "\n第二镜是冰块的特写。";
  const before = creates.length;
  const opened = opens.length;
  await input.fill(text);
  await modes.first().press("ArrowRight");
  assert.equal(await modes.last().getAttribute("aria-pressed"), "true");
  await modes.last().press("ArrowLeft");
  assert.equal(await modes.first().getAttribute("aria-pressed"), "true");
  await modes.last().click();
  assert.equal(await input.inputValue(), text);
  await home.locator(".od-home-language button").last().click();
  await page.setViewportSize({ width: 390, height: 844 });
  await home.getByRole("button", { name: "Add to new canvas" }).waitFor();
  await home.locator(".od-home-bar .od-home-canvases").click();
  await home.getByRole("heading", { name: "Continue editing" }).waitFor();
  assert.ok(await home.locator("header").evaluate(el => el.scrollWidth <= el.clientWidth));
  await home.locator(".od-home-bar").getByRole("button", { name: "Home", exact: true }).click();
  await page.setViewportSize({ width: 1440, height: 900 });
  await home.locator(".od-home-language button").first().click();
  assert.equal(await input.inputValue(), text);
  assert.equal(creates.length, before);
  assert.equal(opens.length, opened);

  const loseSave = async route => {
    if (route.request().postDataJSON().type !== "canvas.show") return route.continue();
    const response = await route.fetch();
    assert.ok(response.ok());
    await route.fulfill({ status: 503, json: { detail: "Lost response" } });
  };
  await page.route("**/commands", loseSave);
  await page.route("**/receipts/*", route => route.fulfill({ status: 503, json: {} }));
  await input.press("Control+Enter");
  const alert = home.getByRole("alert");
  await alert.waitFor();
  await page.unroute("**/commands", loseSave);
  await page.unroute("**/receipts/*");
  const id = creates.at(-1);
  const path = projects + "/" + id;
  const saved = await read(path);
  assert.equal(saved.canvasItems.length, 1);
  const [item] = saved.canvasItems;
  assert.equal(item.binding.role, "material");
  await page.reload();
  await home.getByRole("button", { name: "带入新画布" }).waitFor();
  await input.fill("换成冬日场景");
  await alert.getByRole("button", { name: "重试" }).click();
  await alert.filter({ hasText: "内容已更改" }).waitFor();
  await input.fill(text);
  await create.click();
  await page.waitForURL(base + "/projects/" + id);
  const node = page.locator('.react-flow__node[data-id="' + item.id + '"] .cw-text-display');
  await node.filter({ hasText: brief }).waitFor();
  assert.equal(creates.length, before + 1);
  assert.equal((await read(path)).canvasItems.length, 1);
  const assistant = await read(path + "/assistant");
  assert.equal(assistant.draft, "");
  assert.deepEqual(assistant.messages, []);
  await node.dblclick({ position: { x: 60, y: 35 } });
  const editor = page.locator(".cw-text-editor");
  assert.equal(await editor.inputValue(), text);
  await editor.press("Escape");
  await node.waitFor();
  const rejectMove = route => route.request().postDataJSON().type === "creation.batch"
    ? route.fulfill({ status: 503, json: { detail: "Save unavailable" } })
    : route.continue();
  await page.route("**/commands", rejectMove);
  await node.hover();
  const box = await node.boundingBox();
  await page.mouse.move(box.x + 50, box.y + 45);
  await page.mouse.down();
  await page.mouse.move(box.x + 130, box.y + 110, { steps: 12 });
  await page.mouse.up();
  await page.waitForFunction(({ id, x }) => {
    const element = document.querySelector('.react-flow__node[data-id="' + id + '"] .cw-text-display');
    return element && element.getBoundingClientRect().x > x + 20;
  }, { id: item.id, x: box.x });
  await page.locator(".cw-home").click();
  await page.getByText("当前画布保存失败，未切换项目。").first().waitFor();
  assert.equal(page.url(), base + "/projects/" + id);
  assert.deepEqual((await read(path)).canvasItems[0].position, item.position);
  await page.unroute("**/commands", rejectMove);
  await page.locator(".cw-home").click();
  await input.waitFor();
  const moved = (await read(path)).canvasItems[0];
  assert.notDeepEqual(moved.position, item.position);
  assert.equal(await input.inputValue(), "");
  await input.fill(brief);
  await canvases.click();
  await home.locator(".od-canvas-new").click();
  await page.locator('[data-workspace-mode="canvas"][data-edit-mode="edit"]').waitFor();
  const blankId = creates.at(-1);
  assert.notEqual(blankId, id);
  assert.equal((await read(projects + "/" + blankId)).canvasItems.length, 0);
  await page.locator(".cw-home").click();
  await input.waitFor();
  assert.equal(await input.inputValue(), brief);
  await canvases.click();
  const card = home.locator('[data-project-id="' + id + '"]');
  await home.locator(".od-home-project").first().waitFor();
  const more = home.locator(".od-home-more");
  while (!(await card.count()) && await more.isVisible()) await more.click();
  await card.locator(".od-library-open").click();
  await page.waitForURL(base + "/projects/" + id);
  await page.locator('[data-workspace-mode="canvas"]').waitFor();
  await node.filter({ hasText: brief }).waitFor();
  assert.deepEqual((await read(path)).canvasItems[0].position, moved.position);
  assert.equal(creates.length, before + 2);
  await checkReference(path, moved, text);
  await page.locator(".cw-home").click();
  await input.waitFor();
  await checkCanvasCovers(id);
  await modes.last().click();
  await input.fill("");
  assert.ok(await create.isDisabled());
  const newCanvas = home.locator(".od-canvas-start-blank");
  assert.equal(await newCanvas.innerText(), "新建空白画布");
  await newCanvas.click();
  await page.locator('[data-workspace-mode="canvas"][data-edit-mode="edit"]').waitFor();
  assert.equal(creates.length, before + 3);
  const ordinaryPath = projects + "/" + creates.at(-1);
  assert.equal((await read(ordinaryPath)).canvasItems.length, 0);
  await page.locator('.cw-rail [data-node-kind="text"]').click();
  await page.locator(".cw-text-display").dblclick();
  await editor.fill(text);
  await editor.press("Escape");
  const ordinary = await waitForProject(ordinaryPath, project => project.assets.length && project.canvasItems.some(item =>
    item.binding.role === "material" || item.binding.materialOverride));
  await checkReference(ordinaryPath, ordinary.canvasItems[0], text);
  await page.locator(".cw-home").click();
  await input.waitFor();
}

async function checkLayout() {
  await page.evaluate(key => {
    localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
    localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
    localStorage.removeItem("opendirector.assistant-floating.v1");
    localStorage.setItem(key, JSON.stringify({ side: "left", open: false, width: 380 }));
  }, layoutKey);
  await input.fill(brief);
  await create.click();
  await composer.waitFor();
  await checkDraft(creates.at(-1), brief);
  assert.deepEqual(await layout(), { side: "left", open: false, width: 380 });
  await page.locator(".cw-assistant-collapse").click();
  await page.locator(".cw-chat-button").click();
  await composer.waitFor();
  assert.deepEqual(await layout(), { side: "left", open: true, width: 380 });
  await page.reload();
  await page.locator('[data-chat-dock="left"]').waitFor();
  await composer.filter({ hasText: brief }).waitFor();
  await page.locator(".cw-home").click();
  await input.waitFor();
}

async function checkLostResponse(stage) {
  const count = (await read(projects)).projects.length;
  const prior = creates.length;
  const lost = async route => {
    const response = await route.fetch();
    assert.ok(response.ok());
    await route.fulfill({ status: 503, json: { detail: "Response lost" } });
  };
  const path = stage === "create" ? "**/commands" : "**/assistant/draft";
  const receipt = "**/receipts/*";
  if (stage === "create") await page.route(receipt, route => route.fulfill({ status: 503, json: {} }));
  await page.route(path, lost, { times: 1 });
  await input.fill(brief);
  await create.click();
  await home.getByRole("alert").waitFor();
  if (stage === "create") await page.unroute(receipt);
  const id = creates[prior];
  assert.ok((await read(projects)).projects.some(project => project.id === id));
  await page.reload();
  await input.waitFor();
  assert.equal(await input.inputValue(), brief);
  if (stage === "conflict") {
    await home.locator(".od-home-language button").last().click();
    const revised = "A new idea for winter";
    await input.fill(revised);
    await home.getByRole("button", { name: "Retry", exact: true }).click();
    await home.getByRole("alert").filter({ hasText: "already has a draft" }).waitFor();
    assert.equal(creates.length, prior + 1);
    await home.getByRole("button", { name: "Create separately" }).click();
    await composer.waitFor();
    assert.equal(creates.length, prior + 2);
    assert.notEqual(creates.at(-1), id);
    await checkDraft(creates.at(-1), revised);
    assert.equal((await read(projects + "/" + id + "/assistant")).draft, brief);
    await page.locator(".cw-home").click();
    await home.locator(".od-home-language button").first().click();
    return;
  }
  await create.click();
  await composer.waitFor();
  assert.equal(creates.length, prior + 1, stage + " retry must keep the original project");
  await checkDraft(id, brief);
  assert.equal((await read(projects)).projects.length, count + 1);
  await page.locator(".cw-home").click();
  await input.waitFor();
  assert.equal(await input.inputValue(), "");
}

try {
  const count = (await read(projects)).projects.length;
  await page.goto(base + "/?home");
  await input.waitFor({ timeout: 10000 });
  await page.evaluate(() => {
    localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
    localStorage.setItem("opendirector.workspaceMode.v1", "agent");
    localStorage.setItem("opendirector.assistant-layout.v1", JSON.stringify({ open: false, side: "left" }));
    localStorage.setItem("opendirector.assistant-floating.v1", JSON.stringify({ floating: true, position: { x: 0, y: 0 } }));
  });
  await page.reload();
  await home.getByRole("heading", { name: "今天想拍点什么？" }).waitFor();
  await home.locator(".od-home-language button").last().click();
  await home.getByRole("button", { name: "Create", exact: true }).waitFor();
  await page.setViewportSize({ width: 390, height: 844 });
  assert.ok(await home.locator("main").evaluate(el => el.scrollWidth <= el.clientWidth));
  await input.fill("   ");
  assert.ok(await home.locator(".od-home-create").isDisabled());
  await input.fill("Keep this");
  await home.locator(".od-home-example").first().click();
  assert.match(await input.inputValue(), /^Keep this\n.+/);
  assert.equal((await read(projects)).projects.length, count);
  assert.deepEqual(opens, []);
  assert.deepEqual(creates, []);
  await page.setViewportSize({ width: 1440, height: 900 });
  await home.locator(".od-home-language button").first().click();
  await checkHover();
  const text = "给冷萃咖啡拍一支广告，最后一秒出现品牌名。";
  await input.fill(text);
  await page.route("**/assistant/draft", route => route.fulfill({ status: 503, json: { detail: "Unavailable" } }), { times: 1 });
  await home.locator(".od-home-create").dblclick();
  await home.getByRole("alert").waitFor();
  assert.equal(await input.inputValue(), text);
  assert.equal(creates.length, 1);
  await page.reload();
  await home.getByRole("alert").getByRole("button", { name: "重试" }).click();
  const [id] = creates;
  headers["X-OpenDirector-Client-Partition"] = await page.evaluate(() => localStorage.getItem("opendirector.clientPartition.v1"));
  await checkDraft(id, text);
  assert.equal(await page.locator(".cw-assistant-panel[data-floating]").count(), 0);
  assert.equal(await page.evaluate(() => localStorage.getItem("opendirector.workspaceMode.v1")), "agent");
  assert.equal(creates.length, 1);
  const floating = () => page.evaluate(() => JSON.parse(localStorage.getItem("opendirector.assistant-floating.v1")).floating);
  assert.equal(await floating(), true);
  await page.getByRole("button", { name: "停靠到左侧", exact: true }).click();
  await page.locator('[data-chat-dock="left"]').waitFor();
  await page.reload();
  await page.getByTestId("workspace-mode-canvas").click();
  await composer.filter({ hasText: text }).waitFor();
  assert.equal(await floating(), false);
  assert.equal(await page.locator("#canvas-assistant[data-floating]").count(), 0);
  await page.locator('[data-chat-dock="left"]').waitFor();
  await page.locator(".cw-home").click();
  await input.waitFor();
  assert.equal(await input.inputValue(), "");
  await input.fill("留给下一次的想法");
  await home.locator(".od-home-blank").click();
  await page.locator('[data-workspace-mode="canvas"][data-edit-mode="edit"]').waitFor();
  assert.equal(creates.length, 2);
  assert.notEqual(creates[1], id);
  assert.equal((await read(projects + "/" + creates[1])).canvasItems.length, 0);
  assert.equal((await read(projects + "/" + creates[1] + "/assistant")).draft, "");
  await page.locator(".cw-home").click();
  await input.waitFor();
  assert.equal(await input.inputValue(), "留给下一次的想法");
  const original = home.locator('[data-project-id="' + id + '"]');
  await home.locator(".od-home-project").first().waitFor();
  const more = home.locator(".od-home-more");
  while (!(await original.count()) && await more.isVisible()) await more.click();
  await original.locator(".od-library-open").click();
  await page.waitForURL(base + "/projects/" + id);
  await composer.filter({ hasText: text }).waitFor();
  await page.reload();
  await composer.filter({ hasText: text }).waitFor();
  assert.deepEqual(failures, []);
  assert.deepEqual(sends, []);
  assert.equal((await read(projects)).projects.length, count + 2);
  await page.locator(".cw-home").click();
  await input.waitFor();
  await checkCanvasEntry();
  await home.locator(".od-home-modes button").last().click();
  await input.fill(brief);
  await create.click();
  await page.locator(".cw-text-display").filter({ hasText: brief }).waitFor();
  const freshPath = projects + "/" + creates.at(-1);
  await checkReference(freshPath, (await read(freshPath)).canvasItems[0], brief);
  await page.locator(".cw-home").click();
  await checkTextWriteRecovery();
  await checkLayout();
  await checkLostResponse("create");
  await checkLostResponse("draft");
  await checkLostResponse("conflict");
  await checkAdmission(create, brief);
  await checkAdmission(create, brief, true);
  await checkAdmission(blank, "");
  await create.click();
  await composer.waitFor();
  await checkDraft(creates.at(-1), brief);
  assert.equal(await page.evaluate(() => localStorage.getItem("opendirector.modelSetup.v1")), "dismissed");
  assert.deepEqual(failures, []);
  assert.deepEqual(sends, []);
  console.log(JSON.stringify({ count, creates, sends, failures }));
} catch (error) {
  console.error(page.url(), (await page.locator("body").innerText()).slice(0, 600), { failures, creates, opens, sends });
  throw error;
} finally {
  await browser.close();
}
