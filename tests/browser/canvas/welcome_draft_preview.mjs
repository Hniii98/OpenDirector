import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";
import { attachPageDiagnostics, withFailureDiagnostics } from "../support/pageDiagnostics.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const headers = { "X-OpenDirector-Request": "1", "Content-Type": "application/json" };
async function api(path, method = "GET", body, extraHeaders = {}) {
  const response = await fetch(base + path, {
    method,
    headers: { ...headers, ...extraHeaders },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}
assert.equal((await api("/api/creation-test-health")).isolated, true);
const models = await api("/api/model-configs");
const agent = models.find(model => model.modelId === "fixture-agent");
assert.ok(agent, "Requires the isolated fixture-agent model");
const browser = await launchBrowser();
const composer = '#canvas-assistant [role="textbox"][contenteditable="true"]';
async function createProject(name) {
  const id = crypto.randomUUID();
  await api(`/api/creation/projects/${id}/commands`, "POST", {
    projectId: id, commandId: crypto.randomUUID(), type: "project.create",
    payload: { name: `${name} ${id.slice(0, 8)}` },
  });
  return id;
}

async function delayOpenCanvas(page, delayMs) {
  await page.addInitScript((delay) => {
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const input = args[0];
      const url = typeof input === "string" ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith("/open-canvas")) {
        window.__openCanvasDelayCount = (window.__openCanvasDelayCount ?? 0) + 1;
        await new Promise(resolve => setTimeout(resolve, delay));
      }
      return originalFetch(...args);
    };
  }, delayMs);
}

async function checkLateRelease(locale) {
  const id = await createProject(`Late release ${locale}`);
  const path = `/api/creation/projects/${id}`;
  const url = `${base}/projects/${id}`;
  const owner = await browser.newPage({ locale });
  const page = await browser.newPage({ locale });
  const ownerDiagnostics = await attachPageDiagnostics(owner);
  const previewDiagnostics = await attachPageDiagnostics(page);
  const mode = async session => (await api(path + "/edit-session", "GET", undefined,
    { "X-OpenDirector-Session": session })).mode;
  const session = tab => tab.evaluate(() => sessionStorage.getItem("opendirector.session.v1"));
  const forced = [];
  const claims = [];
  page.on("request", request => {
    if (request.method() === "POST" && request.url().endsWith(path + "/edit-session")) forced.push(request.url());
    if (request.url().endsWith(path + "/edit-session/claim-if-free")) claims.push(request.url());
  });
  try {
    await withFailureDiagnostics(ownerDiagnostics, `owner initial load (${locale})`, async () => {
      await owner.goto(url);
      await owner.locator('[data-edit-mode="edit"]').waitFor();
    });
    const original = await session(owner);
    await page.bringToFront();
    await withFailureDiagnostics(previewDiagnostics, `preview initial load (${locale})`, async () => {
      const subscribed = page.waitForResponse(response => response.url().includes(path + "/subscribe?"));
      subscribed.catch(() => {});
      await page.goto(url);
      await subscribed;
      await page.locator('[data-edit-mode="preview"] .cw-edit-request').waitFor();
    });
    assert.equal(await mode(original), "edit");
    assert.equal(await mode(await session(page)), "preview");

    await withFailureDiagnostics(ownerDiagnostics, `owner reload (${locale})`, async () => {
      await delayOpenCanvas(owner, 300);
      const reopened = owner.waitForResponse(response => response.url().endsWith(path + "/open-canvas"));
      reopened.catch(() => {});
      await owner.reload();
      const response = await reopened;
      assert.equal((await response.json()).editing.mode, "edit");
      await owner.locator('[data-edit-mode="edit"]').waitFor();
      assert.equal(await owner.evaluate(() => window.__openCanvasDelayCount), 1);
    });
    assert.equal(await mode(await session(page)), "preview");
    assert.deepEqual(claims, []);

    await withFailureDiagnostics(previewDiagnostics, `preview takeover (${locale})`, async () => {
      await owner.goto("about:blank");
      await page.locator('[data-edit-mode="edit"]').waitFor({ timeout: 15000 });
    });
    assert.equal(claims.length, 1);
    assert.equal(await mode(original), "preview");
    assert.equal(await mode(await session(page)), "edit");
    assert.equal(await page.locator("dialog.cw-welcome").count(), 0);
    const draft = locale === "zh-CN" ? "交接后的第一句台词" : "First line after release";
    const saved = page.waitForResponse(response => response.request().method() === "PUT" &&
      response.url().endsWith(path + "/assistant/draft") && response.request().postDataJSON()?.draft === draft);
    await page.locator(composer).fill(draft);
    const receipt = await saved;
    assert.equal(receipt.status(), 200);
    const partition = receipt.request().headers()["x-opendirector-client-partition"];
    assert.ok(partition);
    await withFailureDiagnostics(previewDiagnostics, `preview draft reload (${locale})`, async () => {
      await page.reload();
      await page.locator('[data-edit-mode="edit"]').waitFor();
      await page.locator(composer).filter({ hasText: draft }).click();
      assert.equal(await page.locator("dialog.cw-welcome, .cw-edit-request").count(), 0);
    });
    assert.equal((await api(path + "/assistant", "GET", undefined,
      { "X-OpenDirector-Client-Partition": partition })).draft, draft);
    assert.deepEqual(forced, []);
  } finally {
    await ownerDiagnostics.dispose();
    await previewDiagnostics.dispose();
    await owner.close();
    await page.close();
  }
}

async function checkFreshSetup(locale) {
  const id = await createProject(`Fresh setup ${locale}`);
  const page = await browser.newPage({ locale });
  try {
    await page.route("**/api/model-configs", route => route.fulfill({ json: [] }));
    await page.goto(`${base}/projects/${id}`);
    const welcome = page.locator("dialog.cw-welcome");
    const zh = locale === "zh-CN";
    await welcome.getByRole("button", { name: zh ? "开始设置" : "Get started", exact: true }).click();
    await welcome.getByRole("button", { name: zh ? "配置语言模型" : "Set up a language model", exact: true }).waitFor();
  } finally {
    await page.close();
  }
}

async function checkExplicitSettings(locale, resume) {
  const zh = locale === "zh-CN";
  const id = await createProject(`Model settings ${locale}`);
  const page = await browser.newPage({ locale });
  page.setDefaultTimeout(15000);
  if (resume) await page.addInitScript(() => {
    sessionStorage.setItem("opendirector.returnToSetup", JSON.stringify({ recipe: "missing-recipe" }));
  });
  const catalog = Promise.withResolvers();
  let fail = true;
  await page.route("**/api/model-configs", async route => {
    await catalog.promise;
    if (fail) await route.fulfill({ status: 503, json: {} });
    else await route.fulfill({ json: [] });
  });
  const settings = page.locator("#settings-dialog");
  const welcome = page.locator("dialog.cw-welcome");
  try {
    await page.goto(`${base}/projects/${id}?setup=models`);
    await settings.waitFor();
    assert.equal(await page.evaluate(() => localStorage.getItem("opendirector.modelSetup.v1")), null);
    await settings.getByText(zh ? "正在读取模型配置…" : "Loading model configuration…", { exact: true }).waitFor();
    catalog.resolve();
    const retry = settings.getByRole("button", { name: zh ? "重新读取" : "Reload", exact: true });
    await retry.waitFor();
    assert.equal(await welcome.count(), 0);
    if (resume) {
      fail = false;
      await retry.click();
      await settings.getByRole("tab", { name: zh ? "本地模型" : "Local models", selected: true }).waitFor();
    }
    await settings.locator(".cw-settings-close").click();
    if (resume) {
      await page.locator('#canvas-assistant [contenteditable="true"]').first().click();
      assert.equal(await welcome.count(), 0);
    } else {
      await welcome.waitFor();
    }
  } finally {
    catalog.resolve();
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await page.close();
  }
}

try {
  for (const locale of ["en-US", "zh-CN"]) {
    const zh = locale === "zh-CN";
    await checkLateRelease(locale);
    await checkFreshSetup(locale);
    await checkExplicitSettings(locale, false);
    await checkExplicitSettings(locale, true);
    const projectId = await createProject(`Welcome draft ${locale}`);
    const projectPath = `/api/creation/projects/${projectId}`;
    const partition = crypto.randomUUID();
    const readAssistant = () => api(projectPath + "/assistant", "GET", undefined, { "X-OpenDirector-Client-Partition": partition });
    const ownerContext = await browser.newContext({ locale });
    await ownerContext.addInitScript(value => {
      localStorage.setItem("opendirector.clientPartition.v1", value);
    }, partition);
    const owner = await ownerContext.newPage();
    const ownerClaims = [];
    owner.on("request", request => {
      if (request.url().endsWith("/edit-session/claim-if-free")) ownerClaims.push(request.url());
    });
    const catalog = Promise.withResolvers();
    await owner.route("**/api/model-configs", async route => {
      await catalog.promise;
      await route.continue();
    });
    try {
      await owner.goto(`${base}/projects/${projectId}?setup=models`);
      await owner.locator("#settings-dialog .cw-settings-close").click();
    } finally {
      catalog.resolve();
    }
    await owner.locator('[data-edit-mode="edit"]').waitFor();
    const draft = "Existing draft survives preview and takeover";
    const initialSave = owner.waitForResponse(response => response.request().method() === "PUT" &&
      response.url().endsWith(projectPath + "/assistant/draft") && response.request().postDataJSON()?.draft === draft);
    await owner.locator(composer).fill(draft);
    assert.equal((await initialSave).status(), 200);
    assert.equal((await readAssistant()).draft, draft);
    const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
    await context.addInitScript(({ locale, partition }) => {
      localStorage.setItem("opendirector.locale.v1", locale);
      localStorage.setItem("opendirector.clientPartition.v1", partition);
    }, { locale, partition });
    const page = await context.newPage();
    page.setDefaultTimeout(20000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.route("**/assistant/runtimes/default/status", route => route.fulfill({ json: {
      id: "default", label: "Default", group: "default", modelSource: "settings",
      modelOverride: false, available: true, status: "ready",
    } }));
    await page.route(new RegExp(projectPath + "/assistant$"), async route => {
      const response = await route.fetch();
      await route.fulfill({ response, json: { ...await response.json(), revision: 7 } });
    });
    await page.goto(`${base}/projects/${projectId}`);
    await page.locator(".cw-save-status", { hasText: zh ? "预览模式" : "Preview mode" }).waitFor();
    await page.locator("#canvas-assistant").waitFor({ state: "visible" });
    assert.equal(await page.locator("dialog.cw-welcome").count(), 0);
    await page.locator("#canvas-assistant").getByText(draft, { exact: true }).first().waitFor();
    await page.locator(".cw-edit-request").click();
    const welcome = page.locator("dialog.cw-welcome");
    for (const action of ["takeover", "reload"]) {
      if (action === "reload") await page.reload();
      await page.locator('[data-edit-mode="edit"]').waitFor();
      await page.locator(composer).filter({ hasText: draft }).click();
      assert.equal(await welcome.count(), 0, action);
    }
    await page.goto(`${base}/projects/${projectId}?setup=welcome`);
    await welcome.getByRole("button", { name: zh ? "开始设置" : "Get started", exact: true }).click();
    await welcome.getByRole("button", { name: zh ? "配置语言模型" : "Set up a language model", exact: true }).click();
    const saved = page.waitForResponse(response => response.request().method() === "PUT" &&
      response.url().endsWith(projectPath + "/assistant/draft"));
    await welcome.getByRole("button", { name: /fixture-agent/ }).click();
    const receipt = await saved;
    assert.equal(receipt.status(), 200, await receipt.text());
    const payload = receipt.request().postDataJSON();
    for (const field of ["revision", "messages", "activeTurnId"]) assert.equal(field in payload, false);
    await welcome.getByRole("heading", { name: zh ? "选择创作方式" : "Choose how to create", exact: true }).waitFor();
    assert.equal(await welcome.getByRole("alert").count(), 0);
    const persisted = await readAssistant();
    assert.equal(persisted.draft, draft);
    assert.equal(persisted.modelSelections.agent, agent.id);
    await page.goto(`${base}/projects/${projectId}`);
    await page.locator(composer).filter({ hasText: draft }).click();
    assert.equal(await welcome.count(), 0);
    assert.equal((await readAssistant()).modelSelections.agent, agent.id);
    assert.deepEqual(ownerClaims, []);
    assert.deepEqual(errors, []);
    await page.unrouteAll({ behavior: "wait" });
    await ownerContext.close();
    await context.close();
    console.log(`${locale}: automatic editing after release, settings, failed catalog, return to setup, takeover, reload and draft persistence passed`);
  }
} finally {
  for (const context of browser.contexts())
    for (const page of context.pages()) await page.unrouteAll({ behavior: "ignoreErrors" });
  await browser.close();
}
