import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
async function api(path, body) {
  const response = await fetch(base + "/api/" + path, {
    headers: { "X-OpenDirector-Request": "1", "Content-Type": "application/json" },
    ...(body && { method: "POST", body: JSON.stringify(body) }),
  });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}

assert.equal((await api("creation-test-health")).isolated, true);
const catalog = "creation/projects";
const prefix = "Orbit " + crypto.randomUUID().slice(0, 8);
const first = crypto.randomUUID();
const other = crypto.randomUUID();
for (const [projectId, episode] of [[first, 2], [other, 10]]) {
  const receipt = await api(catalog + "/" + projectId + "/commands", {
    type: "project.create", projectId, commandId: crypto.randomUUID(), payload: { name: prefix + " " + episode },
  });
  assert.equal(receipt.status, "applied");
}
const count = (await api(catalog)).projects.length;
const browser = await launchBrowser();
try {
  const context = await browser.newContext({ locale: "en-US", viewport: { width: 1440, height: 900 } });
  await context.addInitScript(() => {
    localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
    localStorage.setItem("opendirector.workspaceMode.v1", "canvas");
  });
  const page = await context.newPage();
  page.setDefaultTimeout(10000);
  const errors = [];
  const projectRequests = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", request => {
    if (request.url().includes("/api/creation/projects/")) projectRequests.push(request.url());
  });
  const library = page.locator(".od-library");
  const search = library.getByRole("searchbox");
  const button = name => page.getByRole("button", { name, exact: true });
  const item = id => library.locator('[data-project-id="' + id + '"]');
  const row = item(first);
  const dialog = page.getByRole("dialog");
  const name = dialog.getByRole("textbox");
  const changed = prefix + " Final";
  const route = "**/api/creation/projects";
  await page.route(route, r => r.fulfill({ status: 503, json: { detail: "Offline" } }));
  await page.goto(base + "/?home");
  await page.locator(".od-home-side .od-project-tab").click();
  await button("Retry").waitFor();
  await page.unroute(route);
  await page.route(route, r => r.fulfill({ json: { projects: [], unreadable: [], warnings: [] } }));
  await button("Retry").click();
  await library.getByText("No projects yet", { exact: true }).waitFor();
  await page.unroute(route);
  await page.reload();
  await page.locator(".od-home textarea").fill("draft");
  await button("All projects").press("Enter");
  await search.fill(prefix.toLowerCase());
  await row.waitFor();
  const ids = () => library.locator("[data-project-id]").evaluateAll(rows => rows.map(row => row.dataset.projectId));
  assert.deepEqual(await ids(), [first, other]);
  await button("List view").click();
  await button("Name ascending").click();
  assert.deepEqual(await ids(), [other, first]);
  assert.equal(await search.inputValue(), prefix.toLowerCase());
  await search.fill(crypto.randomUUID());
  await button("Clear search").click();
  assert.equal(await search.inputValue(), "");
  await search.fill(prefix);
  assert.deepEqual(projectRequests, []);
  const stale = await context.newPage();
  await stale.goto(base + "/?home");
  await stale.locator(".od-home-side .od-project-tab").click();
  await stale.getByRole("searchbox").fill(prefix);
  await stale.locator('.od-library-item[data-project-id="' + first + '"] .od-library-rename').click();
  await row.locator(".od-library-rename").click();
  await name.fill(prefix + " 10");
  await name.press("Enter");
  await dialog.getByRole("alert").waitFor();
  assert.equal((await api(catalog + "/" + first)).project.name, prefix + " 2");
  const offline = r => r.fulfill({ status: 503, json: { detail: "Offline" } });
  await page.route(route, offline);
  await name.fill(changed);
  await name.press("Enter");
  await dialog.waitFor({ state: "hidden" });
  assert.equal(await row.locator("span").innerText(), changed);
  await button("Retry").waitFor();
  await page.unroute(route);
  await button("Retry").click();
  await row.locator(".od-library-rename").waitFor();
  const staleInput = stale.getByRole("dialog").getByRole("textbox");
  await staleInput.fill(prefix + " Stale");
  await staleInput.press("Enter");
  await stale.getByRole("dialog").getByRole("alert").filter({ hasText: "project name changed" }).waitFor();
  assert.equal((await api(catalog + "/" + first)).project.name, changed);
  assert.equal((await api(catalog + "/" + other)).project.name, prefix + " 10");
  assert.ok(!projectRequests.some(url => url.includes(other) || url.endsWith("/open-canvas")));
  const projectPath = catalog + "/" + first;
  const renameIds = [];
  const receiptIds = [];
  let loseResponse = true;
  await page.route("**/" + projectPath + "/commands", async r => {
    const body = r.request().postDataJSON();
    assert.equal(body.type, "project.rename");
    renameIds.push(body.commandId);
    const response = await r.fetch();
    assert.equal((await response.json()).status, "applied");
    if (loseResponse) return offline(r);
    await r.fulfill({ response });
  });
  await page.route("**/" + projectPath + "/receipts/*", r => {
    receiptIds.push(r.request().url().split("/").at(-1));
    return loseResponse ? offline(r) : r.continue();
  });
  const target = prefix + " Master";
  await row.locator(".od-library-rename").click();
  await name.fill(target);
  await name.press("Enter");
  await dialog.getByRole("alert").waitFor();
  assert.equal((await api(projectPath)).project.name, target);
  const original = renameIds[0];
  assert.ok(original);
  assert.ok(receiptIds.includes(original));
  loseResponse = false;
  receiptIds.length = 0;
  await page.route(route, offline);
  await name.press("Enter");
  await dialog.waitFor({ state: "hidden" });
  await button("Retry").waitFor();
  assert.deepEqual(renameIds, [original]);
  assert.deepEqual(receiptIds, [original]);
  assert.equal(await row.locator("span").innerText(), target);

  await stale.reload();
  await stale.locator(".od-home-side .od-project-tab").click();
  await stale.getByRole("searchbox").fill(target);
  await stale.locator('.od-library-item[data-project-id="' + first + '"] .od-library-rename').click();
  await staleInput.fill(changed);
  await staleInput.press("Enter");
  await stale.getByRole("dialog").waitFor({ state: "hidden" });
  assert.equal((await api(projectPath)).project.name, changed);
  await stale.close();
  await page.unroute(route);
  await button("Retry").click();
  await search.fill(prefix);
  await row.getByText(changed, { exact: true }).waitFor();
  for (const title of [target, changed]) {
    await row.locator(".od-library-rename").click();
    await name.fill(title);
    await name.press("Enter");
    await dialog.waitFor({ state: "hidden" });
    assert.equal((await api(projectPath)).project.name, title);
    assert.equal((await api(catalog)).projects.find(item => item.id === first).name, title);
  }
  assert.equal(new Set(renameIds).size, 3);
  assert.equal(renameIds.length, 3);
  await page.unroute("**/" + projectPath + "/commands");
  await page.unroute("**/" + projectPath + "/receipts/*");
  await page.locator(".od-home-side").getByRole("button", { name: "Home", exact: true }).click();
  assert.equal(await page.locator(".od-home textarea").inputValue(), "draft");
  await page.reload();
  await page.locator(".od-home-side .od-project-tab").click();
  await search.fill(changed);
  await row.locator("button").first().click();
  await page.waitForURL(base + "/projects/" + first);
  await page.locator('[data-edit-mode="edit"]').waitFor();
  await page.locator(".cw-home").click();
  const card = page.locator('.od-home-project[data-project-id="' + first + '"] span');
  assert.equal(await card.innerText(), changed);
  await page.locator(".od-home-side .od-home-canvases").click();
  assert.equal(await card.innerText(), changed);
  await page.setViewportSize({ width: 390, height: 844 });
  await button("Projects").click();
  await search.fill(prefix);
  await button("中文").click();
  await button("列表视图").click();
  assert.equal(await search.inputValue(), prefix);
  assert.equal(await page.evaluate(() => document.querySelector(".od-home-bar").scrollWidth <= innerWidth &&
    document.querySelector(".od-home main").scrollWidth <= innerWidth), true);
  const owner = await context.newPage();
  await owner.goto(base + "/projects/" + other);
  await owner.locator('[data-edit-mode="edit"]').waitFor();
  await item(other).locator(".od-library-rename").click();
  await name.fill(prefix + " Locked");
  await name.press("Enter");
  await dialog.getByRole("alert").waitFor();
  assert.equal((await api(catalog + "/" + other)).project.name, prefix + " 10");
  await name.press("Escape");
  await item(other).locator("button").first().click();
  await page.waitForURL(base + "/projects/" + other);
  await page.locator('[data-edit-mode="preview"]').waitFor();
  assert.equal((await api(catalog)).projects.length, count);
  assert.deepEqual(errors, []);
  console.log({ first, other, changed, count });
} finally {
  await browser.close();
}
