import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { join } from "node:path";
import { launchBrowser } from "../engine.mjs";
import {
  startZhipuCatalog,
  zhipuBaseURL as canonicalURL,
  zhipuFixtureKey as fixtureKey,
  zhipuModelsPath,
} from "../zhipu_catalog_fixture.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
const output = process.env.MODEL_SELECT_SCREENSHOT_DIR ?? "/tmp/opendirector-model-select-evidence";
const bundled = ["glm-5.3", "glm-5.3-flash", "glm-5.2"];
const modelIds = [
  "glm-4.5", "glm-4.5-air", "glm-4.6", "glm-4.6-flash", "glm-4.7", "glm-4.7-air",
  "glm-4.7-flash", "glm-4.8", "glm-4.8-air", "glm-4.9", "glm-4.9-air", "glm-5", "glm-5-air",
];
const headers = { "X-OpenDirector-Request": "1", "Content-Type": "application/json" };

async function call(path, { method = "GET", body, page } = {}) {
  const partition = page ? await page.evaluate(() =>
    localStorage.getItem("opendirector.clientPartition.v1") ?? "") : null;
  const response = await fetch(api + path, {
    method,
    headers: partition === null ? headers : { ...headers, "X-OpenDirector-Client-Partition": partition },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  assert.ok(response.ok, `Fixture API ${method} ${path}: ${response.status}`);
  return response.status === 204 ? null : response.json();
}

async function until(read, accept, label) {
  const deadline = Date.now() + 15000;
  for (;;) {
    const value = await read();
    if (accept(value)) return value;
    assert.ok(Date.now() < deadline, `${label}: ${JSON.stringify(value)}`);
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
}

async function deleteService(configId) {
  const response = await fetch(`${api}/api/model-services/${configId}`, { method: "DELETE", headers });
  assert.ok(response.ok || response.status === 404, `Fixture API DELETE model service: ${response.status}`);
}

const health = await call("/api/creation-test-health");
assert.equal(health.isolated, true, "Run only against creation_server.py");
assert.equal(health.provider, "fixture");
const webHealth = await (await fetch(`${base}/api/creation-test-health`, { headers })).json();
assert.equal(webHealth.root, health.root, "Web proxy must use the same isolated API");

const removed = new Set();
for (const config of await call("/api/model-configs")) {
  const service = config.providerId ?? config.id;
  if (config.url.replace(/\/+$/, "") !== canonicalURL || removed.has(service)) continue;
  await deleteService(config.id);
  removed.add(service);
}

await mkdir(output, { recursive: true });
const copy = {
  "zh-CN": {
    settings: "设置", models: "模型接入", agentOverview: "文本模型", add: "添加服务",
    provider: "提供商", zhipu: "智谱 BigModel", fetch: "获取模型", fetching: "正在获取模型列表",
    fetched: "已获取 13 个模型",
    save: "保存服务", cancel: "取消", manage: "管理", refresh: "刷新列表",
    enabled: "将启用 13 个模型", none: "请选择至少一个模型",
    showDetails: id => `展开 ${id} 的服务能力`,
    hideDetails: id => `收起 ${id} 的服务能力`,
    capabilities: "服务能力", textInput: "文本", imageInput: "图片理解",
    videoInput: "视频理解", audioInput: "音频理解",
    selectAll: "全选 13 个模型", deselectAll: "取消全选", count: n => `${n} 个模型`,
    search: "搜索模型", selectionRequired: "请选择至少一个模型", saveDisabled: true,
    startSetup: "开始设置", configureLanguage: "配置语言模型", addLanguage: "添加语言模型",
    current: "当前", currentAria: id => `将 ${id} 设为当前模型`,
    wizardCount: n => `${n} 个模型`,
    willEnableOne: model => `将启用 1 个模型，保存后使用 ${model} 继续`,
    saveAndContinue: "保存并继续", chooseMode: "选择创作方式",
  },
  "en-US": {
    settings: "Settings", models: "Model connections", agentOverview: "Text model", add: "Add service",
    provider: "Provider", zhipu: "Zhipu BigModel", fetch: "Fetch models",
    save: "Save service", cancel: "Cancel", manage: "Manage", refresh: "Refresh list",
    enabled: "Will enable 13 models", none: "Select at least one model",
    showDetails: id => `Show service capabilities for ${id}`,
    hideDetails: id => `Hide service capabilities for ${id}`,
    capabilities: "Service capabilities", textInput: "Text", imageInput: "Image understanding",
    videoInput: "Video understanding", audioInput: "Audio understanding",
    selectAll: "Select all 13 models", deselectAll: "Deselect all", count: n => `${n} models`,
    search: "Search models", selectionRequired: "Select at least one model", saveDisabled: true,
    startSetup: "Get started", configureLanguage: "Set up a language model", addLanguage: "Add a language model",
    current: "Current", currentAria: id => `Use ${id} as the current model`,
    willEnableCurrent: model => `Will enable 2 models; continue with ${model}`,
    willEnableOne: model => `Will enable 1 model; continue with ${model}`,
    saveAndContinue: "Save and continue", chooseMode: "Choose how to create",
  },
};

const browser = await launchBrowser();
let createdService = null;
const createdConfigIds = [];
let catalog = null;
try {
  const page = await browser.newPage({ locale: "zh-CN", viewport: { width: 1500, height: 1000 } });
  page.setDefaultTimeout(15000);
  await page.addInitScript(() => {
    localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
    localStorage.setItem("opendirector.locale.v1", "zh-CN");
  });
  let catalogGate = Promise.resolve();
  catalog = await startZhipuCatalog(page, () => ({ status: 200, ids: modelIds, ready: catalogGate }));
  const button = (name, scope = page) => scope.getByRole("button", { name, exact: true });
  const picker = page.locator(".cw-model-picker");
  const footer = page.locator(".cw-model-save-status");
  const checked = () =>
    page.locator(".cw-model-option").evaluateAll(rows =>
      rows.filter(row => row.querySelector('input[type="checkbox"]').checked).length);
  const rowOf = (id, scope = page) => scope.locator(".cw-model-option")
    .filter({ has: scope.getByRole("checkbox", { name: id, exact: true }) });
  async function openAgentServices(labels, target = page) {
    await button(labels.settings, target).click();
    await button(labels.models, target).click();
    await target.locator(".cw-model-setup-row")
      .filter({ has: target.getByText(labels.agentOverview, { exact: true }) })
      .getByRole("button").click();
  }
  async function newProject(locale) {
    const id = crypto.randomUUID();
    await call(`/api/creation/projects/${id}/commands`, {
      method: "POST",
      body: { commandId: crypto.randomUUID(), projectId: id, type: "project.create",
        payload: { name: `Model select all ${locale} ${id.slice(0, 8)}` } },
    });
    return `${base}/ai-tool/ai-canvas/${id}?creation=unified`;
  }

  await page.goto(await newProject("zh-CN"));
  await openAgentServices(copy["zh-CN"]);
  await button(copy["zh-CN"].add).click();
  await page.getByRole("combobox", { name: copy["zh-CN"].provider, exact: true }).click();
  await page.getByRole("option", { name: copy["zh-CN"].zhipu, exact: true }).click();
  assert.equal(await page.locator(".cw-model-option").count(), bundled.length, "The preset starts with its bundled models");
  assert.equal(await checked(), bundled.length);
  await page.getByLabel("API Key", { exact: true }).fill(fixtureKey);

  await button(copy["zh-CN"].fetch).click();
  await until(
    () => catalog.requests.length,
    (count) => count > 0,
    "catalogue request",
  );
  await picker.getByText(copy["zh-CN"].count(modelIds.length), { exact: true }).waitFor();
  assert.deepEqual(catalog.requests, [{ method: "GET", path: zhipuModelsPath, authorized: true }]);
  assert.deepEqual(
    await page.locator(".cw-model-option").evaluateAll(rows => rows.map(row => row.querySelector("label").innerText.split("\n")[0].trim())),
    modelIds,
    "A stale bundled selection must not survive discovery",
  );
  assert.equal(await checked(), modelIds.length, "One API key selects every discovered model");
  await footer.getByText(copy["zh-CN"].enabled, { exact: true }).waitFor();

  const toolbar = await picker.evaluate(element => {
    const heading = element.querySelector(".cw-model-picker-heading").cloneNode(true);
    heading.querySelectorAll(".sr-only").forEach((item) => item.remove());
    return {
      heading: heading.textContent,
      extra: element.querySelectorAll(".cw-model-filterbar, .cw-model-search, .cw-model-bulk-action").length,
    };
  });
  assert.doesNotMatch(toolbar.heading, /已获取 13 个模型/, `the heading does not repeat the count row: ${toolbar.heading}`);
  assert.doesNotMatch(toolbar.heading, /已选/, "the heading does not repeat the selection count");
  assert.equal(
    await picker.getByText(copy["zh-CN"].count(modelIds.length), { exact: true }).count(),
    1,
    "the model count appears once",
  );
  assert.equal(toolbar.extra, 3, "the picker keeps a search box and a bulk selection row");
  assert.equal(await picker.locator(".cw-model-filter").count(), 0,
    "the compact form does not offer the selected-only filter");
  const bulk = picker.locator(".cw-model-bulk-action");
  const bulkLook = await bulk.evaluate(element => {
    const style = getComputedStyle(element);
    element.focus();
    return {
      border: style.borderTopWidth,
      background: style.backgroundColor,
      color: style.color,
      focused: element === document.activeElement,
      height: Math.round(element.getBoundingClientRect().height),
    };
  });
  assert.notEqual(bulkLook.border, "0px", "the bulk control has a visible border");
  assert.notEqual(bulkLook.background, "rgba(0, 0, 0, 0)", "the bulk control has a visible background");
  assert.ok(bulkLook.focused, "the bulk control is keyboard focusable");
  assert.ok(bulkLook.height >= 30, `the bulk control is a real button: ${bulkLook.height}px`);
  assert.equal(await bulk.innerText(), copy["zh-CN"].deselectAll);
  await bulk.click();
  assert.equal(await checked(), 0, "deselect all clears the current list");
  await footer.getByText(copy["zh-CN"].none, { exact: true }).waitFor();
  assert.equal(await button(copy["zh-CN"].save).isDisabled(), true, "an empty selection cannot be saved");
  await bulk.click();
  assert.equal(await checked(), modelIds.length, "select all enables the current list");
  await footer.getByText(copy["zh-CN"].enabled, { exact: true }).waitFor();

  const search = picker.getByLabel(copy["zh-CN"].search, { exact: true });
  await search.fill("4.7");
  assert.equal(await page.locator(".cw-model-option").count(), 3, "search filters the visible rows");
  assert.equal(await picker.locator(".cw-model-bulk").innerText(), [copy["zh-CN"].count(modelIds.length), copy["zh-CN"].deselectAll].join("\n"));
  await page.locator(".cw-model-option").first().getByRole("checkbox").uncheck();
  assert.equal(await bulk.innerText(), "全选 3 个模型", "the bulk label counts only the visible rows");
  await picker.screenshot({ path: join(output, "zh-CN-search-count.png") });
  await bulk.click();
  assert.equal(await checked(), 3, "select all checks every visible row");
  assert.equal(await bulk.innerText(), copy["zh-CN"].deselectAll);
  await search.fill("");
  assert.equal(await page.locator(".cw-model-option").count(), modelIds.length);
  assert.equal(await checked(), modelIds.length, "rows outside the filter keep their selection");

  const heights = await page.locator(".cw-model-option").evaluateAll(rows =>
    rows.map(row => Math.round(row.getBoundingClientRect().height)));
  assert.deepEqual(heights.map(height => height <= 48), modelIds.map(() => true),
    `selected rows keep one line: ${heights}`);
  const listWindow = await picker.locator(".cw-model-options").evaluate((element) => {
    const style = getComputedStyle(element);
    return {
      overflowY: style.overflowY,
      maxHeight: style.maxHeight,
      clientHeight: element.clientHeight,
      scrollHeight: element.scrollHeight,
    };
  });
  assert.match(listWindow.overflowY, /auto|scroll/, "the model list has its own vertical scroll");
  assert.notEqual(listWindow.maxHeight, "none", "the model list is capped instead of growing the page");
  assert.ok(listWindow.clientHeight <= 360, `the model list stays inside a compact window: ${JSON.stringify(listWindow)}`);
  assert.ok(listWindow.scrollHeight > listWindow.clientHeight,
    `a long model list scrolls inside the window: ${JSON.stringify(listWindow)}`);
  assert.equal(await page.locator(".cw-model-option-details").count(), 0,
    "details start collapsed");
  const firstRow = rowOf(modelIds[0]);
  const detailsToggle = firstRow.getByRole("button", { name: copy["zh-CN"].showDetails(modelIds[0]), exact: true });
  assert.equal(await detailsToggle.getAttribute("aria-expanded"), "false");
  assert.equal((await detailsToggle.innerText()).trim(), copy["zh-CN"].capabilities,
    "the service capability toggle is a visible row control");
  await detailsToggle.click();
  const details = page.locator(".cw-model-option-details");
  await details.getByText(copy["zh-CN"].capabilities, { exact: true }).waitFor();
  assert.equal(await details.getByText(copy["zh-CN"].textInput, { exact: true }).count(), 1);
  assert.equal(await details.getByText(copy["zh-CN"].imageInput, { exact: true }).count(), 1);
  assert.equal(await details.getByText(copy["zh-CN"].videoInput, { exact: true }).count(), 1);
  assert.equal(await details.getByText(copy["zh-CN"].audioInput, { exact: true }).count(), 1);
  const imageCheckbox = details.getByRole("checkbox", { name: copy["zh-CN"].imageInput, exact: true });
  const imageInitial = await imageCheckbox.isChecked();
  await (imageInitial ? imageCheckbox.uncheck() : imageCheckbox.check());
  assert.equal(await imageCheckbox.isChecked(), !imageInitial,
    "input modalities are editable from the row details");
  await (imageInitial ? imageCheckbox.check() : imageCheckbox.uncheck());
  assert.equal(await imageCheckbox.isChecked(), imageInitial, "the edited modality can be restored");
  assert.equal(await details.count(), 1, "expanding one model shows its details only");
  await picker.screenshot({ path: join(output, "zh-CN-capabilities.png") });
  assert.ok(await firstRow.evaluate(row => row.getBoundingClientRect().height) > 48,
    "an expanded row grows past one line");
  assert.equal(await checked(), modelIds.length, "expanding details keeps the selection");
  await firstRow.getByRole("button", { name: copy["zh-CN"].hideDetails(modelIds[0]), exact: true }).click();
  assert.equal(await page.locator(".cw-model-option-details").count(), 0,
    "the row collapses again");
  await page.screenshot({ path: join(output, "zh-CN-selected.png"), fullPage: true });

  await page.getByRole("checkbox", { name: modelIds[0], exact: true }).uncheck();
  assert.equal(await checked(), modelIds.length - 1);
  let releaseRefresh;
  catalogGate = new Promise((resolve) => { releaseRefresh = resolve; });
  const requestsBeforeRefresh = catalog.requests.length;
  await button(copy["zh-CN"].refresh).click();
  await picker.getByText(copy["zh-CN"].fetching, { exact: true }).waitFor();
  await until(
    () => catalog.requests.length,
    (count) => count > requestsBeforeRefresh,
    "catalogue refresh request",
  );
  releaseRefresh();
  await until(
    () => button(copy["zh-CN"].refresh).isDisabled(),
    (disabled) => disabled === false,
    "refresh finished",
  );
  await picker.getByText(copy["zh-CN"].fetched, { exact: true }).waitFor();
  assert.equal(await picker.locator(".cw-model-picker-status").evaluate((node) => node.textContent),
    copy["zh-CN"].fetched, "the persistent status region receives the completion text");
  assert.equal(await page.getByRole("checkbox", { name: modelIds[0], exact: true }).isChecked(), false,
    "Discovery must not overwrite an edited selection");
  assert.equal(await checked(), modelIds.length - 1);

  for (const id of modelIds)
    await page.getByRole("checkbox", { name: id, exact: true }).uncheck();
  assert.equal(await checked(), 0);
  await footer.getByText(copy["zh-CN"].none, { exact: true }).waitFor();
  await page.screenshot({ path: join(output, "zh-CN-none.png"), fullPage: true });
  await bulk.click();
  assert.equal(await checked(), modelIds.length, "the bulk button restores a long list in one click");

  const beforeSave = (await call("/api/model-configs")).length;
  await button(copy["zh-CN"].save).click();
  await button(copy["zh-CN"].add).waitFor();
  const configs = await call("/api/model-configs");
  const services = new Set(configs.filter(config => config.url.replace(/\/+$/, "") === canonicalURL)
    .map(config => config.providerId ?? config.id));
  assert.equal(services.size, 1, "One save creates one model service");
  const [serviceId] = services;
  createdService = serviceId;
  const saved = configs.filter(config => config.providerId === serviceId);
  assert.deepEqual(saved.map(config => config.modelId).sort(), [...modelIds].sort());
  assert.equal(saved.every(config => config.kind === "agent" && config.url === canonicalURL), true);
  assert.equal(configs.length - beforeSave, modelIds.length, "One save writes a config per enabled model");

  const english = await browser.newPage({ locale: "en-US", viewport: { width: 1500, height: 1000 } });
  try {
    english.setDefaultTimeout(15000);
    await english.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
    });
    await english.goto(await newProject("en-US"));
    await openAgentServices(copy["en-US"], english);
    await english.locator(".cw-model-service").filter({ hasText: canonicalURL }).first()
      .getByRole("button", { name: copy["en-US"].manage, exact: true }).click();
    const englishPicker = english.locator(".cw-model-picker");
    await englishPicker.locator(".cw-model-option").first().waitFor();
    assert.equal(await englishPicker.locator(".cw-model-filterbar, .cw-model-search, .cw-model-bulk-action").count(), 3,
      "the English picker keeps the search box and bulk selection row");
    const englishBulk = englishPicker.locator(".cw-model-bulk-action");
    assert.equal(await englishBulk.innerText(), copy["en-US"].deselectAll);
    assert.equal(await englishPicker.getByLabel(copy["en-US"].search, { exact: true }).count(), 1);
    assert.doesNotMatch(await englishPicker.locator(".cw-model-filterbar").innerText(), /[\u3400-\u9fff]/);
    await englishBulk.click();
    assert.equal(
      await english.locator(".cw-model-option").evaluateAll(rows =>
        rows.filter(row => row.querySelector('input[type="checkbox"]').checked).length),
      0,
    );
    await englishBulk.click();
    await english.locator(".cw-model-option").first().getByRole("checkbox").waitFor();
    const englishFirst = english.locator(".cw-model-option").first();
    const englishToggle = englishFirst.getByRole("button", { name: copy["en-US"].showDetails(modelIds[0]), exact: true });
    assert.equal((await englishToggle.getAttribute("aria-label")), copy["en-US"].showDetails(modelIds[0]));
    assert.equal((await englishToggle.innerText()).trim(), copy["en-US"].capabilities,
      "the English capability toggle is visible and labelled");
    await englishToggle.click();
    const englishDetails = english.locator(".cw-model-option-details");
    await englishDetails.getByText(copy["en-US"].capabilities, { exact: true }).waitFor();
    assert.equal(await englishDetails.getByText(copy["en-US"].imageInput, { exact: true }).count(), 1);
    assert.equal(await englishDetails.getByText(copy["en-US"].videoInput, { exact: true }).count(), 1);
    assert.equal(await englishDetails.getByText(copy["en-US"].audioInput, { exact: true }).count(), 1);
    assert.doesNotMatch(await englishDetails.innerText(), /[\u3400-\u9fff]/);
    await english.screenshot({ path: join(output, "en-US-selected.png"), fullPage: true });
    assert.equal(
      await english.locator(".cw-model-option").evaluateAll(rows =>
        rows.filter(row => row.querySelector('input[type="checkbox"]').checked).length),
      modelIds.length,
      "a saved service opens with its enabled models checked",
    );
    await english.getByRole("button", { name: copy["en-US"].cancel, exact: true }).click();
    await english.locator(".cw-model-service").filter({ hasText: canonicalURL }).first()
      .getByRole("button", { name: copy["en-US"].manage, exact: true }).waitFor();
  } finally {
    await english.close();
  }

  const manual = await browser.newPage({ locale: "zh-CN", viewport: { width: 1500, height: 1000 } });
  try {
    manual.setDefaultTimeout(15000);
    await manual.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "zh-CN");
    });
    await manual.goto(await newProject("manual"));
    await openAgentServices(copy["zh-CN"], manual);
    await button(copy["zh-CN"].add, manual).click();
    const manualPicker = manual.locator(".cw-model-picker");
    let manualModelsResponse = [];
    await manual.route("**/api/model-configs/discover", (route) =>
      route.fulfill({ json: { models: manualModelsResponse } }));
    await manual.getByLabel("服务地址（Base URL）").fill("http://127.0.0.1:12345/v1");
    await manual.getByRole("checkbox", { name: "无需密钥", exact: true }).check();
    const manualIds = ["manual-a", "manual-b", "manual-c", "manual-d", "manual-e"];
    for (const id of manualIds) {
      await button("手动添加", manualPicker).click();
      await manualPicker.locator(".cw-model-manual input").fill(id);
      await button("添加", manualPicker.locator(".cw-model-manual")).click();
    }
    assert.equal(await manualPicker.locator(".cw-model-option").count(), manualIds.length,
      "manually added models render as rows");
    assert.equal(await manualPicker.locator(".cw-model-bulk > span").innerText(),
      copy["zh-CN"].count(manualIds.length),
      "the count row counts every rendered model, not only fetched ones");
    assert.equal(await manualPicker.locator(".cw-model-picker-status").evaluate((node) => node.textContent),
      "", "manual rows do not claim the service returned no models");
    const emptyResponse = manual.waitForResponse((response) =>
      response.url().includes("/api/model-configs/discover") && response.request().method() === "POST");
    await button(copy["zh-CN"].fetch, manualPicker).click();
    await emptyResponse;
    await manualPicker.getByText("服务未返回模型", { exact: true }).waitFor();
    assert.equal(await manualPicker.locator(".cw-model-option").count(), manualIds.length,
      "an empty service response keeps the manually added rows");
    assert.equal(await manualPicker.locator(".cw-model-picker-status").evaluate((node) => node.textContent),
      "服务未返回模型", "an empty service response is still reported beside the manual rows");
    assert.equal(await button(copy["zh-CN"].deselectAll, manualPicker).count(), 1,
      "the bulk action covers the added rows");
    await manual.screenshot({ path: join(output, "manual-empty-result.png"), fullPage: true });
    manualModelsResponse = modelIds;
    const fetchedResponse = manual.waitForResponse((response) =>
      response.url().includes("/api/model-configs/discover") && response.request().method() === "POST");
    await button(copy["zh-CN"].refresh, manualPicker).click();
    await fetchedResponse;
    await manualPicker.getByText(copy["zh-CN"].fetched, { exact: true }).waitFor();
    await button("手动添加", manualPicker).click();
    await manualPicker.locator(".cw-model-manual input").fill("manual-f");
    await button("添加", manualPicker.locator(".cw-model-manual")).click();
    assert.equal(await manualPicker.locator(".cw-model-bulk > span").innerText(),
      copy["zh-CN"].count(modelIds.length + manualIds.length + 1),
      "the count row includes the fetched and manual rows");
    assert.equal(await manualPicker.locator(".cw-model-picker-status .sr-only").count(), 0,
      "a manual row keeps the fetched status visible instead of sr-only");
    await manual.screenshot({ path: join(output, "fetched-with-manual.png"), fullPage: true });
  } finally {
    await manual.close();
  }

  const wizard = await browser.newPage({ locale: "zh-CN", viewport: { width: 1440, height: 1000 } });
  try {
    wizard.setDefaultTimeout(15000);
    await wizard.addInitScript(() => localStorage.setItem("opendirector.locale.v1", "zh-CN"));
    const wizardModels = Array.from({ length: 40 }, (_, index) =>
      `wizard-model-${String(index + 1).padStart(2, "0")}`);
    await wizard.route("**/api/model-configs/discover", (route) =>
      route.fulfill({ json: { models: wizardModels } }));
    const wizardId = crypto.randomUUID();
    await call(`/api/creation/projects/${wizardId}/commands`, {
      method: "POST",
      body: { commandId: crypto.randomUUID(), projectId: wizardId, type: "project.create",
        payload: { name: `Model select wizard ${wizardId.slice(0, 8)}` } },
    });
    await wizard.goto(`${base}/ai-tool/ai-canvas/${wizardId}?setup=welcome`);
    const dialog = wizard.locator("dialog.cw-welcome");
    await button(copy["zh-CN"].startSetup, dialog).click();
    await button(copy["zh-CN"].configureLanguage, dialog).click();
    await button(copy["zh-CN"].addLanguage, dialog).click();
    await wizard.getByRole("combobox", { name: "提供商", exact: true }).click();
    await wizard.getByRole("option", { name: copy["zh-CN"].zhipu, exact: true }).click();
    await wizard.getByLabel("API Key", { exact: true }).fill(fixtureKey);
    await button(copy["zh-CN"].fetch, dialog).click();
    await dialog.getByText(copy["zh-CN"].wizardCount(wizardModels.length), { exact: true }).waitFor();
    const wizardPicker = dialog.locator(".cw-model-picker");
    const wizardWindow = await wizardPicker.locator(".cw-model-options").evaluate((element) => {
      const style = getComputedStyle(element);
      return {
        overflowY: style.overflowY,
        maxHeight: style.maxHeight,
        clientHeight: element.clientHeight,
        scrollHeight: element.scrollHeight,
      };
    });
    assert.match(wizardWindow.overflowY, /auto|scroll/, "the wizard model list has its own vertical scroll");
    assert.notEqual(wizardWindow.maxHeight, "none", "the wizard model list is capped");
    assert.ok(wizardWindow.clientHeight <= 360,
      `the wizard model list stays inside a compact window: ${JSON.stringify(wizardWindow)}`);
    assert.ok(wizardWindow.scrollHeight > wizardWindow.clientHeight,
      `a long wizard model list scrolls inside the window: ${JSON.stringify(wizardWindow)}`);
    const wizardPrimaryId = wizardModels[11];
    const wizardRadios = wizardPicker.getByRole("radio");
    assert.equal(await wizardRadios.count(), wizardModels.length,
      "every selected wizard model can be chosen as the current model");
    assert.equal((await wizardPicker.locator(".cw-model-current").first().innerText()).trim(), copy["zh-CN"].current);
    assert.equal(await wizardPicker.getByRole("radio", { name: copy["zh-CN"].currentAria(wizardModels[0]) }).isChecked(), true,
      "the first selected model starts as the current model");
    await wizardPicker.getByRole("radio", { name: copy["zh-CN"].currentAria(wizardPrimaryId) }).check();
    assert.equal(await wizardPicker.getByRole("radio", { name: copy["zh-CN"].currentAria(wizardPrimaryId) }).isChecked(), true);
    assert.equal(await wizardPicker.getByRole("radio", { name: copy["zh-CN"].currentAria(wizardModels[0]) }).isChecked(), false,
      "only one language model is the current model");
    await dialog.locator(".cw-model-save-status").getByText(
      `将启用 ${wizardModels.length} 个模型，保存后使用 ${wizardPrimaryId} 继续`, { exact: true }).waitFor();
    await wizard.screenshot({ path: join(output, "zh-CN-wizard-current.png") });
    const wizardRows = await wizardPicker.locator(".cw-model-option").evaluateAll(rows =>
      rows.map(row => Math.round(row.getBoundingClientRect().height)));
    assert.deepEqual(wizardRows.map(height => height <= 48), wizardModels.map(() => true),
      `wizard rows stay one line until expanded: ${wizardRows}`);
    const wizardToggle = wizardPicker.locator(".cw-model-option").first().locator(".cw-model-row-toggle");
    assert.equal(await wizardToggle.getAttribute("aria-label"), copy["zh-CN"].showDetails(wizardModels[0]));
    assert.equal((await wizardToggle.innerText()).trim(), copy["zh-CN"].capabilities,
      "the wizard capability toggle is a visible labelled row control");
    await wizardToggle.click();
    const wizardDetails = dialog.locator(".cw-model-option-details");
    await wizardDetails.getByText(copy["zh-CN"].textInput, { exact: true }).waitFor();
    assert.equal(await wizardDetails.getByText(copy["zh-CN"].imageInput, { exact: true }).count(), 1);
    assert.equal(await wizardDetails.getByText(copy["zh-CN"].videoInput, { exact: true }).count(), 1);
    assert.equal(await wizardDetails.getByText(copy["zh-CN"].audioInput, { exact: true }).count(), 1);
    const wizardImage = wizardDetails.getByRole("checkbox", { name: copy["zh-CN"].imageInput, exact: true });
    const wizardImageInitial = await wizardImage.isChecked();
    await (wizardImageInitial ? wizardImage.uncheck() : wizardImage.check());
    assert.equal(await wizardImage.isChecked(), !wizardImageInitial,
      "wizard input modalities are editable");
    await wizardPicker.screenshot({ path: join(output, "zh-CN-wizard-capabilities.png") });
    await (wizardImageInitial ? wizardImage.check() : wizardImage.uncheck());
    await wizardToggle.click();
    await wizard.screenshot({ path: join(output, "zh-CN-wizard-selected.png") });
    const wizardSave = wizard.waitForResponse((response) =>
      response.url().endsWith("/api/model-configs/batch") && response.request().method() === "POST");
    await button(copy["zh-CN"].saveAndContinue, dialog).click();
    const wizardReceipt = await wizardSave;
    assert.ok(wizardReceipt.ok(), await wizardReceipt.text());
    const wizardSaved = await wizardReceipt.json();
    createdConfigIds.push(...wizardSaved.map((item) => item.id));
    const wizardChosen = wizardSaved.find((item) => item.modelId === wizardPrimaryId);
    assert.ok(wizardChosen, "the chosen current model is saved with the service");
    await dialog.getByRole("heading", { name: copy["zh-CN"].chooseMode, exact: true }).waitFor();
    await wizard.screenshot({ path: join(output, "zh-CN-wizard-mode.png") });
    const wizardAssistant = await call(`/api/creation/projects/${wizardId}/assistant`, { page: wizard });
    assert.equal(wizardAssistant.modelSelections.agent, wizardChosen.id,
      "saving with the chosen current model lands directly on creation mode selection");
    console.log(JSON.stringify({ wizardWindow }));
  } finally {
    await wizard.close();
  }

  const bailianWizard = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 1000 } });
  try {
    bailianWizard.setDefaultTimeout(15000);
    await bailianWizard.addInitScript(() => localStorage.setItem("opendirector.locale.v1", "en-US"));
    await bailianWizard.route("**/api/model-configs/discover", (route) =>
      route.fulfill({ json: { models: ["qwen-max", "qwen-plus"] } }));
    await bailianWizard.route("**/api/model-configs/discover-many", (route) => {
      const { kinds: requested } = route.request().postDataJSON();
      const models = {
        agent: ["qwen-max", "qwen-plus"],
        image: ["qwen-image-3.0"],
        video: ["happywan"],
        audio: ["qwen3-tts-flash"],
      };
      return route.fulfill({
        json: {
          results: requested.map(({ kind, protocol }) => ({
            kind, protocol, error: null, models: models[kind] ?? [],
          })),
        },
      });
    });
    const bailianProjectId = crypto.randomUUID();
    await call(`/api/creation/projects/${bailianProjectId}/commands`, {
      method: "POST",
      body: { commandId: crypto.randomUUID(), projectId: bailianProjectId, type: "project.create",
        payload: { name: `Model select Bailian ${bailianProjectId.slice(0, 8)}` } },
    });
    await bailianWizard.goto(`${base}/ai-tool/ai-canvas/${bailianProjectId}?setup=welcome`);
    const bailianDialog = bailianWizard.locator("dialog.cw-welcome");
    await button(copy["en-US"].startSetup, bailianDialog).click();
    await button(copy["en-US"].configureLanguage, bailianDialog).click();
    await button(copy["en-US"].addLanguage, bailianDialog).click();
    await bailianWizard.getByRole("combobox", { name: "Provider", exact: true }).click();
    await bailianWizard.getByRole("option", { name: "Alibaba Cloud Model Studio (Beijing)", exact: true }).click();
    await bailianDialog.locator("summary").filter({ hasText: "Advanced connection settings" }).click();
    const bailianBeijing = "https://dashscope.aliyuncs.com/compatible-mode/v1";
    const bailianIntl = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1";
    const bailianBase = bailianDialog.getByLabel("Service URL (Base URL)", { exact: true });
    const bailianKey = bailianDialog.getByLabel("API Key", { exact: true });
    const bailianProvider = bailianWizard.getByRole("combobox", { name: "Provider", exact: true });
    await bailianDialog.getByText("Using the default Alibaba Cloud Model Studio (Beijing) address", { exact: true }).waitFor();
    const beijingKeyLink = bailianDialog.getByRole("link", {
      name: "Get a Model Studio API key (Beijing)", exact: true,
    });
    assert.equal(await beijingKeyLink.getAttribute("href"),
      "https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key");
    await bailianBase.fill(bailianIntl);
    await bailianDialog.getByText("Using the default Alibaba Cloud Model Studio (Singapore) address", { exact: true }).waitFor();
    assert.match(await bailianProvider.innerText(), /Alibaba Cloud Model Studio \(Singapore\)/);
    const intlKeyLink = bailianDialog.getByRole("link", {
      name: "Get a Model Studio API key (Singapore)", exact: true,
    });
    assert.equal(await intlKeyLink.getAttribute("href"),
      "https://bailian.console.aliyun.com/ap-southeast-1/model/settings/api-key");
    await bailianKey.fill("fixture-bailian");
    await bailianBase.fill("https://ws-fixture.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1");
    await bailianDialog.getByText("Detected workspace ws-fixture · Singapore", { exact: true }).waitFor();
    assert.equal(await bailianKey.inputValue(), "fixture-bailian",
      "canonical key carries into the same workspace region");
    assert.equal(await bailianBase.inputValue(),
      "https://ws-fixture.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1");
    await bailianBase.fill(bailianBeijing);
    assert.equal(await bailianKey.inputValue(), "",
      "switching workspace region to canonical Beijing clears the key");
    await bailianKey.fill("fixture-bailian");
    await bailianBase.fill(bailianIntl);
    assert.equal(await bailianKey.inputValue(), "",
      "switching canonical Beijing to Singapore clears the key");
    await bailianDialog.getByText("Using the default Alibaba Cloud Model Studio (Singapore) address", { exact: true }).waitFor();
    await bailianBase.fill(bailianBeijing);
    await bailianKey.fill("beijing-canonical");
    await bailianBase.fill("https://ws-fixture.ap-southeast-1.maas.aliyuncs.com/compatible-mode/v1");
    assert.equal(await bailianKey.inputValue(), "",
      "switching canonical Beijing to Singapore workspace clears the key");
    await bailianBase.fill(bailianIntl);
    await bailianKey.fill("singapore-canonical");
    await bailianBase.fill("https://ws-fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1");
    assert.equal(await bailianKey.inputValue(), "",
      "switching canonical Singapore to Beijing workspace clears the key");
    await bailianBase.fill(bailianIntl);
    await bailianDialog.getByText("Using the default Alibaba Cloud Model Studio (Singapore) address", { exact: true }).waitFor();
    await bailianKey.fill("fixture-bailian");
    const bailianForm = bailianDialog.getByRole("form", { name: "Add service" });
    const bailianAgent = bailianForm.getByRole("region", { name: "Chat agent" });
    await bailianAgent.waitFor();
    assert.equal(await bailianForm.getByRole("button", {
      name: "Configure all modalities with one API key", exact: true,
    }).count(), 0, "Bailian setup no longer requires the extra configure-all step");
    await button(copy["en-US"].fetch, bailianDialog).click();
    const qwenMaxBox = bailianAgent.getByRole("checkbox", { name: "qwen-max", exact: true });
    const qwenPlusBox = bailianAgent.getByRole("checkbox", { name: "qwen-plus", exact: true });
    const qwenPresetBox = bailianAgent.getByRole("checkbox", { name: "qwen3.8-max", exact: true });
    await qwenMaxBox.waitFor();
    assert.equal(await qwenPresetBox.isChecked(), true,
      "the preset agent model stays the single default after discovery");
    assert.equal(await qwenMaxBox.isChecked(), false);
    assert.equal(await qwenPlusBox.isChecked(), false);
    await qwenPresetBox.uncheck();
    await qwenMaxBox.check();
    await qwenPlusBox.uncheck();
    await qwenPlusBox.check();
    assert.equal(await qwenMaxBox.isChecked(), true,
      "other discovered agent models can be selected manually");
    assert.equal(await qwenPlusBox.isChecked(), true);
    const bailianSaveWait = bailianWizard.waitForResponse((response) =>
      response.url().endsWith("/api/model-configs/connections")
      && response.request().method() === "POST");
    await button(copy["en-US"].saveAndContinue, bailianDialog).click();
    const bailianSave = await bailianSaveWait;
    assert.ok(bailianSave.ok(), await bailianSave.text());
    const bailianReceipt = await bailianSave.json();
    createdConfigIds.push(...bailianReceipt.saved.map((item) => item.id));
    const savedBailianAgent = bailianReceipt.saved.filter((item) => item.kind === "agent");
    assert.deepEqual(savedBailianAgent.map((item) => item.modelId).sort(), ["qwen-max", "qwen-plus"]);
    assert.equal(bailianReceipt.saved.every((item) => item.url === bailianIntl), true,
      "all modalities keep the international canonical URL through multi-modal save");
    const chosenBailianAgent = savedBailianAgent[0];
    assert.ok(chosenBailianAgent);
    await bailianDialog.getByRole("heading", { name: copy["en-US"].chooseMode, exact: true }).waitFor();
    const bailianAssistant = await call(`/api/creation/projects/${bailianProjectId}/assistant`, { page: bailianWizard });
    assert.equal(bailianAssistant.modelSelections.agent, chosenBailianAgent.id,
      "the first saved agent model becomes primary through multi-modal save");
  } finally {
    await bailianWizard.close();
  }

  const savedBailianEdit = await call("/api/model-configs/batch", {
    method: "POST",
    body: {
      kind: "agent", url: "https://dashscope.aliyuncs.com/compatible-mode/v1",
      modelIds: ["qwen-plus"], apiKey: "fixture-bailian", protocol: "openai",
      connectionType: "api", authMode: "bearer",
    },
  });
  createdConfigIds.push(...savedBailianEdit.map((item) => item.id));
  const bailianEdit = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 1000 } });
  try {
    bailianEdit.setDefaultTimeout(15000);
    await bailianEdit.addInitScript(() => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", "en-US");
    });
    await bailianEdit.goto(await newProject("bailian-edit"));
    await openAgentServices(copy["en-US"], bailianEdit);
    await bailianEdit.locator(".cw-model-service").filter({ hasText: "qwen-plus" }).first()
      .getByRole("button", { name: copy["en-US"].manage, exact: true }).click();
    const editForm = bailianEdit.getByRole("form", { name: "Edit service", exact: true });
    const editModel = editForm.getByRole("checkbox", { name: "qwen-plus", exact: true });
    await editModel.waitFor();
    assert.equal(await editModel.isChecked(), true);
    await editForm.locator("summary").filter({ hasText: "Advanced connection settings" }).click();
    await editForm.getByLabel("API Key", { exact: true }).fill("fixture-bailian-updated");
    assert.equal(await editModel.isVisible(), true, "an API key edit keeps the saved model row");
    assert.equal(await editModel.isChecked(), true, "an API key edit keeps the saved model selected");
    const proxy = editForm.getByLabel("Network connection mode");
    await proxy.selectOption(await proxy.inputValue() === "system" ? "direct" : "system");
    assert.equal(await editModel.isVisible(), true, "a proxy edit keeps the saved model row");
    assert.equal(await editModel.isChecked(), true, "a proxy edit keeps the saved model selected");
  } finally {
    await bailianEdit.close();
  }

  const englishWizard = await browser.newPage({ locale: "en-US", viewport: { width: 1440, height: 1000 } });
  try {
    englishWizard.setDefaultTimeout(15000);
    await englishWizard.addInitScript(() => localStorage.setItem("opendirector.locale.v1", "en-US"));
    const englishModels = ["wizard-en-01", "wizard-en-02"];
    await englishWizard.route("**/api/model-configs/discover", (route) =>
      route.fulfill({ json: { models: englishModels } }));
    const englishWizardId = crypto.randomUUID();
    await call(`/api/creation/projects/${englishWizardId}/commands`, {
      method: "POST",
      body: { commandId: crypto.randomUUID(), projectId: englishWizardId, type: "project.create",
        payload: { name: `Model select wizard en ${englishWizardId.slice(0, 8)}` } },
    });
    await englishWizard.goto(`${base}/ai-tool/ai-canvas/${englishWizardId}?setup=welcome`);
    const englishDialog = englishWizard.locator("dialog.cw-welcome");
    await button(copy["en-US"].startSetup, englishDialog).click();
    await button(copy["en-US"].configureLanguage, englishDialog).click();
    await button(copy["en-US"].addLanguage, englishDialog).click();
    await englishWizard.getByRole("combobox", { name: "Provider", exact: true }).click();
    await englishWizard.getByRole("option", { name: copy["en-US"].zhipu, exact: true }).click();
    await englishWizard.getByLabel("API Key", { exact: true }).fill(fixtureKey);
    await button(copy["en-US"].fetch, englishDialog).click();
    const englishWizardPicker = englishDialog.locator(".cw-model-picker");
    await englishWizardPicker.getByRole("radio", { name: copy["en-US"].currentAria(englishModels[1]), exact: true }).waitFor();
    assert.equal((await englishWizardPicker.locator(".cw-model-current").first().innerText()).trim(), copy["en-US"].current);
    await englishWizardPicker.getByRole("radio", { name: copy["en-US"].currentAria(englishModels[1]), exact: true }).check();
    await englishDialog.locator(".cw-model-save-status").getByText(
      copy["en-US"].willEnableCurrent(englishModels[1]), { exact: true }).waitFor();
    assert.doesNotMatch(await englishDialog.locator(".cw-model-save-status").innerText(), /[\u3400-\u9fff]/);
    await englishWizard.screenshot({ path: join(output, "en-US-wizard-current.png") });
  } finally {
    await englishWizard.close();
  }

  for (const locale of ["zh-CN", "en-US"]) {
    const soloWizard = await browser.newPage({ locale, viewport: { width: 1440, height: 1000 } });
    try {
      soloWizard.setDefaultTimeout(15000);
      await soloWizard.addInitScript((value) => localStorage.setItem("opendirector.locale.v1", value), locale);
      const soloModel = `solo-model-${locale === "zh-CN" ? "zh" : "en"}`;
      await soloWizard.route("**/api/model-configs/discover", (route) =>
        route.fulfill({ json: { models: [soloModel] } }));
      const soloProjectId = crypto.randomUUID();
      await call(`/api/creation/projects/${soloProjectId}/commands`, {
        method: "POST",
        body: { commandId: crypto.randomUUID(), projectId: soloProjectId, type: "project.create",
          payload: { name: `Model select wizard solo ${locale} ${soloProjectId.slice(0, 8)}` } },
      });
      await soloWizard.goto(`${base}/ai-tool/ai-canvas/${soloProjectId}?setup=welcome`);
      const soloDialog = soloWizard.locator("dialog.cw-welcome");
      const labels = copy[locale];
      await button(labels.startSetup, soloDialog).click();
      await button(labels.configureLanguage, soloDialog).click();
      await button(labels.addLanguage, soloDialog).click();
      await soloWizard.getByRole("combobox", { name: locale === "zh-CN" ? "提供商" : "Provider", exact: true }).click();
      await soloWizard.getByRole("option", { name: labels.zhipu, exact: true }).click();
      await soloWizard.getByLabel("API Key", { exact: true }).fill(fixtureKey);
      await button(labels.fetch, soloDialog).click();
      const soloPicker = soloDialog.locator(".cw-model-picker");
      const soloRadio = soloPicker.getByRole("radio", { name: labels.currentAria(soloModel), exact: true });
      await soloRadio.waitFor();
      assert.equal(await soloRadio.isChecked(), true,
        `${locale}: the single selected model is the current model`);
      await soloDialog.locator(".cw-model-save-status").getByText(
        labels.willEnableOne(soloModel), { exact: true }).waitFor();
      const soloSave = soloWizard.waitForResponse((response) =>
        response.url().endsWith("/api/model-configs/batch") && response.request().method() === "POST");
      await button(labels.saveAndContinue, soloDialog).click();
      const soloReceipt = await soloSave;
      assert.ok(soloReceipt.ok(), await soloReceipt.text());
      const soloSaved = await soloReceipt.json();
      createdConfigIds.push(...soloSaved.map((item) => item.id));
      const soloChosen = soloSaved.find((item) => item.modelId === soloModel);
      assert.ok(soloChosen, `${locale}: the single chosen model is saved`);
      await soloDialog.getByRole("heading", { name: labels.chooseMode, exact: true }).waitFor();
      const soloAssistant = await call(`/api/creation/projects/${soloProjectId}/assistant`, { page: soloWizard });
      assert.equal(soloAssistant.modelSelections.agent, soloChosen.id,
        `${locale}: saving one chosen model lands on creation mode selection with that model selected`);
    } finally {
      await soloWizard.close();
    }
  }

  assert.equal(catalog.requests.length, 2, "Only the Chinese page discovers models");
  assert.ok(catalog.requests.every((request) =>
    request.method === "GET" && request.path === zhipuModelsPath && request.authorized));
  console.log(JSON.stringify({
    passed: true,
    checks: [
      "discovery selects every returned model for a new service",
      "a stale bundled selection does not survive discovery",
      "the picker keeps a visible, keyboard-focusable search box and bulk select-all button",
      "bulk selection applies to the visible rows only",
      "selected models stay one line until their capability details are expanded",
      "a long model list scrolls inside a bounded window",
      "the first-run wizard model list scrolls inside a bounded window",
      "the wizard lets the user pick one current model and saving lands directly on creation mode selection",
      "the chosen current model stays primary through multi-modal Bailian save",
      "international Bailian agent setup shows the regional key link, workspace note, and clears keys across canonical regions",
      "editing a saved out-of-preset Bailian model keeps it visible and selected across key and proxy edits",
      "the first-run wizard current-model controls are localized in both languages",
      "a single selected language model is current and named in the footer in both languages",
      "each selected model exposes its service capability toggle and editable input modality controls",
      "the first-run wizard exposes the labelled capability toggle and modality controls",
      "an edited selection survives refresh",
      "clearing every checkbox asks for a selection",
      "one save writes one service with every enabled model",
      "both languages label the capability row",
    ],
  }));
} finally {
  if (createdService) {
    for (const config of await call("/api/model-configs")) {
      if (config.providerId === createdService || config.id === createdService)
        await deleteService(config.id);
    }
  }
  for (const id of createdConfigIds) await deleteService(id);
  await browser.close();
  catalog?.close();
}
