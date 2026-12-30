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
const autoId = crypto.randomUUID();
const literalId = crypto.randomUUID();
const index = 10000 + Math.floor(Math.random() * 90000);
const english = `Untitled project (${index})`;
const chinese = `未命名项目（${index}）`;
for (const [projectId, payload] of [[autoId, { name: chinese, defaultNameIndex: index }], [literalId, { name: english }]]) {
  const receipt = await api(catalog + "/" + projectId + "/commands", {
    type: "project.create", projectId, commandId: crypto.randomUUID(), payload,
  });
  assert.equal(receipt.status, "applied");
}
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
  const shortcuts = page.locator(".od-home-side");
  const cards = page.locator(".od-home-projects [data-project-id]");
  await cards.first().waitFor();
  const more = page.locator(".od-home-more");
  while (await more.isVisible()) await more.click();
  const episodes = (await cards.evaluateAll(items => items.map(item => item.dataset.projectId)))
    .filter(id => id === first || id === other);
  assert.deepEqual(episodes, [first, other]);
  await button("All projects").press("Enter");
  await search.fill(prefix.toLowerCase());
  await row.waitFor();
  const ids = () => library.locator("[data-project-id]").evaluateAll(rows => rows.map(row => row.dataset.projectId));
  assert.deepEqual(await ids(), [first, other]);
  await button("List view").click();
  await button("Name ascending").click();
  assert.deepEqual(await ids(), [other, first]);
  assert.equal(await search.inputValue(), prefix.toLowerCase());
  assert.equal(await library.locator("[aria-live]").innerText(), "Results · 2 / " + count);
  await shortcuts.locator(".od-home-canvases").click();
  const canvasSearch = page.getByRole("searchbox", { name: "Search by canvas name or code" });
  await canvasSearch.fill(prefix + " 10");
  assert.equal(await cards.count(), 1);
  assert.equal(await cards.getAttribute("data-project-id"), other);
  await canvasSearch.fill(prefix + " missing");
  assert.equal(await cards.count(), 0);
  await page.locator(".od-library-empty").waitFor();
  await canvasSearch.press("Escape");
  assert.equal(await canvasSearch.inputValue(), "");
  await shortcuts.locator(".od-project-tab").click();
  assert.equal(await search.inputValue(), prefix.toLowerCase());
  assert.equal(await button("List view").getAttribute("aria-pressed"), "true");
  assert.deepEqual(await ids(), [other, first]);
  await shortcuts.getByRole("button", { name: "Home", exact: true }).click();
  await button("All projects").click();
  assert.equal(await search.inputValue(), "");
  assert.equal(await button("List view").getAttribute("aria-pressed"), "true");
  await search.fill(prefix);
  await search.press("Escape");
  assert.equal(await search.inputValue(), "");
  await search.fill(crypto.randomUUID());
  await button("Clear search").click();
  assert.equal(await search.evaluate(el => el === document.activeElement), true);
  assert.equal(await search.inputValue(), "");
  await search.fill(prefix);
  assert.deepEqual(projectRequests, []);
  await search.fill(english);
  const identifier = item(autoId).locator(".od-project-label");
  const code = await identifier.innerText();
  assert.match(code, /^#[A-F0-9]+$/);
  assert.notEqual(code, await item(literalId).locator(".od-project-label").innerText());
  await search.fill(code.toLowerCase());
  assert.deepEqual(await ids(), [autoId]);
  await item(autoId).locator(".od-library-rename").click();
  assert.equal(await name.inputValue(), english);
  assert.ok((await dialog.locator("h2").innerText()).includes(code));
  await name.fill("Cancelled rename");
  await name.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await search.fill(String(index));
  await button("中文").click();
  assert.equal(await item(autoId).locator(".od-library-open span").innerText(), chinese);
  assert.equal(await item(literalId).locator(".od-library-open span").innerText(), english);
  assert.equal(await identifier.count(), 0);
  await button("EN").click();
  assert.equal(await identifier.innerText(), code);
  assert.deepEqual(projectRequests, [], "filter, cancel and translate should never open or change a project");
  await search.fill(prefix);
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
  const pencil = page.locator('.od-home-project[data-project-id="' + first + '"] .od-library-rename');
  await pencil.press("Enter");
  await name.press("Escape");
  await page.waitForFunction(() => document.activeElement?.classList.contains("od-library-rename"));
  assert.equal((await api(projectPath)).project.name, changed);
  await pencil.click();
  await name.fill(changed + " Home");
  await name.press("Enter");
  await dialog.waitFor({ state: "hidden" });
  assert.equal((await api(projectPath)).project.name, changed + " Home");
  assert.equal(await card.innerText(), changed + " Home");
  await shortcuts.locator(".od-home-canvases").click();
  assert.equal(await card.innerText(), changed + " Home");
  await pencil.click();
  await name.fill(changed);
  await name.press("Enter");
  await dialog.waitFor({ state: "hidden" });
  assert.equal((await api(projectPath)).project.name, changed);
  assert.equal(await card.innerText(), changed);
  assert.equal(await page.url(), base + "/?home");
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
  await dialog.getByRole("alert").filter({ hasText: "请在编辑窗口中改名" }).waitFor();
  assert.equal((await api(catalog + "/" + other)).project.name, prefix + " 10");
  await name.press("Escape");
  await item(other).locator("button").first().click();
  await page.waitForURL(base + "/projects/" + other);
  await page.locator('[data-edit-mode="preview"]').waitFor();
  await owner.close();
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.locator(".cw-home").click();
  await button("EN").click();
  await shortcuts.locator(".od-home-canvases").click();
  await canvasSearch.fill(code);
  assert.equal(await cards.getAttribute("data-project-id"), autoId);
  await cards.locator(".od-library-open").click();
  await page.waitForURL(base + "/projects/" + autoId);
  await page.locator('[data-edit-mode="edit"]').waitFor();
  await button("Switch project").click();
  const menu = page.locator(".cw-project-dropdown");
  await menu.getByRole("searchbox").fill(code);
  const selected = menu.getByRole("menuitemradio");
  await selected.waitFor();
  assert.equal(await selected.getAttribute("aria-checked"), "true");
  assert.equal(await selected.locator(".cw-project-code").innerText(), code);
  await selected.hover();
  const actions = menu.locator(".cw-project-more");
  await actions.click();
  await menu.locator(".cw-project-actions button").first().click();
  assert.equal(await name.inputValue(), english);
  await name.fill("Do not save");
  await name.press("Home");
  assert.equal(await name.evaluate(input => input.selectionStart), 0);
  await name.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await page.waitForFunction(() => document.activeElement?.classList.contains("cw-project-more"));
  assert.equal((await api(catalog + "/" + autoId)).project.defaultNameIndex, index);
  assert.equal((await api(catalog + "/" + literalId)).project.name, english);
  assert.equal((await api(catalog)).projects.length, count);
  const moved = crypto.randomUUID();
  for (let episode = 11; episode <= 21; episode++) {
    const projectId = episode === 11 ? moved : crypto.randomUUID();
    const receipt = await api(catalog + "/" + projectId + "/commands", {
      type: "project.create", projectId, commandId: crypto.randomUUID(), payload: { name: prefix + " " + episode },
    });
    assert.equal(receipt.status, "applied");
  }
  await page.locator(".cw-home").click();
  await shortcuts.locator(".od-home-canvases").click();
  await canvasSearch.fill(prefix);
  const movedCard = page.locator('.od-home-project[data-project-id="' + moved + '"]');
  await movedCard.locator(".od-library-rename").click();
  await name.fill(prefix + " Z");
  const holdRefresh = async () => {
    const gate = Promise.withResolvers();
    await page.route(route, async r => {
      await gate.promise;
      await r.continue();
    }, { times: 1 });
    return gate.resolve;
  };
  const release = await holdRefresh();
  const atClose = await dialog.evaluateHandle((element, id) => {
    const state = {};
    const observer = new MutationObserver(() => {
      if (element.isConnected) return;
      observer.disconnect();
      state.disabled = document.querySelector(`[data-project-id="${id}"] .od-library-rename`)?.disabled;
    });
    observer.observe(element.parentElement, { childList: true });
    return state;
  }, moved);
  try {
    await name.press("Enter");
    await dialog.waitFor({ state: "hidden" });
    await movedCard.getByText(prefix + " Z", { exact: true }).waitFor();
    assert.equal(await canvasSearch.inputValue(), prefix);
    assert.equal(await cards.count(), 13);
    assert.equal((await atClose.jsonValue()).disabled, true);
    await movedCard.locator(".od-library-rename:disabled").waitFor();
  } finally {
    release();
    await atClose.dispose();
  }
  await movedCard.locator(".od-library-rename:enabled:focus").waitFor();
  await canvasSearch.fill(english);
  const literal = page.locator('.od-library-item[data-project-id="' + literalId + '"]');
  const literalCode = await literal.locator(".od-project-label").innerText();
  const query = literalCode.toLowerCase();
  const renameLiteral = async title => {
    await literal.locator(".od-library-rename").click();
    await name.fill(title);
    await name.press("Enter");
    await dialog.waitFor({ state: "hidden" });
    assert.equal((await api(catalog + "/" + literalId)).project.name, title);
  };
  for (const [field, title] of [[canvasSearch, english.toUpperCase()], [search, english]]) {
    if (field === search) await shortcuts.locator(".od-project-tab").click();
    await field.fill(query);
    await renameLiteral(title);
    assert.equal(await field.inputValue(), query);
    await literal.locator(".od-library-rename:focus").waitFor();
    assert.equal(await literal.locator(".od-project-label").innerText(), literalCode);
    assert.equal(await page.locator(".od-library-item").count(), 1);
  }
  const unique = prefix + " Solo";
  const resume = await holdRefresh();
  try {
    await renameLiteral(unique);
    await literal.locator(".od-library-rename:disabled").waitFor();
    await search.focus();
  } finally {
    resume();
  }
  await literal.locator(".od-library-rename:enabled").waitFor();
  assert.equal(await search.evaluate(el => el === document.activeElement), true);
  assert.equal(await search.inputValue(), unique);
  await literal.getByText(unique, { exact: true }).waitFor();
  assert.equal(await literal.locator(".od-project-label").count(), 0);
  assert.deepEqual(errors, []);
  console.log({ first, other, changed, count });
} finally {
  await browser.close();
}
