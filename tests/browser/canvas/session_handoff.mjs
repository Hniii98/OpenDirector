import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";

const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
const headers = { "X-OpenDirector-Request": "1", "Content-Type": "application/json" };

async function call(path, body) {
  const response = await fetch(api + path, {
    headers,
    ...(body === undefined ? {} : { method: "POST", body: JSON.stringify(body) }),
  });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}
async function read(path, partition = "") {
  const response = await fetch(api + path, {
    headers: partition ? { ...headers, "X-OpenDirector-Client-Partition": partition } : headers,
  });
  assert.ok(response.ok, await response.clone().text());
  return response.json();
}
async function until(readValue, matches, label, timeout = 15000) {
  const deadline = Date.now() + timeout;
  for (;;) {
    const value = await readValue();
    if (matches(value)) return value;
    assert.ok(Date.now() < deadline, `${label}: ${JSON.stringify(value)}`);
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
}
async function createProject(name) {
  const id = crypto.randomUUID();
  await call(`/api/creation/projects/${id}/commands`, {
    projectId: id, commandId: crypto.randomUUID(), type: "project.create", payload: { name },
  });
  return { id };
}
async function addTextNode(page, projectId) {
  const itemId = crypto.randomUUID(), specId = crypto.randomUUID();
  const session = await page.evaluate(async () => (await import("/src/backend/api.ts")).sessionId);
  const response = await fetch(`${api}/api/creation/projects/${projectId}/commands`, {
    method: "POST",
    headers: { ...headers, "X-OpenDirector-Session": session },
    body: JSON.stringify({
      projectId,
      commandId: crypto.randomUUID(),
      type: "creation.batch",
      payload: { operations: [
        { type: "generationSpec.create", payload: { spec: { id: specId, projectId, kind: "text", purpose: "draft" } } },
        { type: "canvas.show", payload: { item: { id: itemId, projectId, kind: "text", title: "Handoff node",
          position: { x: 200, y: 100 }, binding: { role: "empty", draftSpec: { id: specId } } } } },
      ] },
    }),
  });
  assert.ok(response.ok, await response.clone().text());
  const batch = await response.json();
  assert.equal(batch.status, "applied", JSON.stringify(batch));
  await page.locator(`.react-flow__node[data-id="${itemId}"]`).waitFor();
  return itemId;
}

const browser = await launchBrowser();
try {
  for (const locale of ["en-US", "zh-CN"]) {
    const copy = locale === "zh-CN" ? {
      open: "在新标签页打开",
      request: "在此编辑",
      mode: "预览模式",
      saved: "已保存到本机",
      chat: "与 AI 对话",
      editorLabel: "消息内容",
      preparing: "正在保存当前修改，准备交接编辑权…",
      saveFailed: "另一个窗口保存失败",
      keptFailed: "保存失败，未交接编辑权",
      busy: "另一个窗口正在编辑或操作中",
      keptBusy: "由于当前窗口仍在编辑或拖动",
      canvasStorageFailed: "最新画布修改未能备份到本地。此前已有的本地备份仍会保留",
      staleDraft: "下方的本地草稿是较早的备份",
      staleBackup: "发现较早的画布备份",
      restoreBackup: "恢复备份",
      discardBackup: "丢弃备份",
    } : {
      open: "Open in new tab",
      request: "Edit in this window",
      mode: "Preview mode",
      saved: "Saved on this device",
      chat: "Chat with AI",
      editorLabel: "Message content",
      preparing: "Saving your current changes before handing over editing…",
      saveFailed: "The other window could not save its changes",
      keptFailed: "Saving failed, so editing was not handed over",
      busy: "The other window is busy editing or dragging",
      keptBusy: "Editing was not handed over because this window was still editing or dragging",
      canvasStorageFailed: "Latest canvas changes could not be backed up locally. Any earlier local backup was kept",
      staleDraft: "This local draft is an older backup",
      staleBackup: "An older canvas backup is available",
      restoreBackup: "Restore backup",
      discardBackup: "Discard backup",
    };
    const context = await browser.newContext({ locale, viewport: { width: 1280, height: 840 } });
    await context.addInitScript((value) => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", value);
      localStorage.setItem("opendirector.theme.v1", value === "en-US" ? "dark" : "light");
    }, locale);

    const assistantEditor = async (page, editable = true) => {
      const toggle = page.locator(".cw-chat-button");
      if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
      const panel = page.locator("#canvas-assistant");
      await panel.waitFor({ state: "visible" });
      const editor = panel.getByRole("textbox", { name: copy.editorLabel, exact: true });
      await editor.waitFor();
      if (editable)
        await until(() => editor.getAttribute("aria-disabled"), (value) => value !== "true",
          "assistant composer must be ready", 20000);
      return { panel, editor };
    };
    const renameNode = async (page, currentTitle, nextTitle) => {
      const title = page.locator(".cw-node-title").filter({ hasText: currentTitle });
      await title.waitFor();
      await title.dblclick();
      const input = page.locator(".cw-node-title-input");
      await input.fill(nextTitle);
      await input.press("Enter");
    };
    const openEditor = async (url) => {
      const page = await context.newPage();
      page.setDefaultTimeout(20000);
      await page.goto(url);
      await page.getByText(copy.saved, { exact: true }).waitFor({ state: "attached" });
      await page.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      const { panel, editor } = await assistantEditor(page);
      return { page, panel, editor };
    };
    const partitionFor = (page) => page.evaluate(() => localStorage.getItem("opendirector.clientPartition.v1") ?? "");
    const canvasDraftBackup = (page) => page.evaluate(() => {
      for (let index = 0; index < sessionStorage.length; index += 1) {
        const key = sessionStorage.key(index);
        if (key?.includes("canvasDraft")) return sessionStorage.getItem(key) ?? "";
      }
      return "";
    });
    const openPreview = async (page) => {
      await page.locator(".cw-project-chevron").click();
      const row = page.locator(".cw-project-row").filter({ has: page.locator('[aria-checked="true"]') });
      await row.hover();
      const popup = context.waitForEvent("page", { timeout: 20000 });
      await row.getByTitle(copy.open, { exact: true }).click();
      const preview = await popup;
      await page.keyboard.press("Escape");
      preview.setDefaultTimeout(20000);
      const root = preview.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]');
      await root.getByText(copy.mode, { exact: true }).waitFor();
      return { page: preview, root };
    };

    try {
      const first = await createProject(`Handoff save ${locale} ${crypto.randomUUID().slice(0, 8)}`);
      let { page: a, editor: editorA } = await openEditor(`${base}/projects/${first.id}`);
      const partition = await partitionFor(a);
      first.itemId = await addTextNode(a, first.id);
      const preview1 = await openPreview(a);
      const draftText = locale === "zh-CN" ? "第二句正在保存，天亮了我们就出发。" : "Second sentence saved before handoff.";
      const editedTitle = locale === "zh-CN" ? "交接前修改的节点" : "Edited before handoff";
      const releaseCanvas = Promise.withResolvers(), releaseDraft = Promise.withResolvers();
      const canvasSeen = a.waitForRequest(r => r.url().endsWith("/commands") && r.postData()?.includes(editedTitle));
      const draftSeen = a.waitForRequest(r => r.url().endsWith("/assistant/draft") && r.postData()?.includes(draftText));
      const releaseConfirm = Promise.withResolvers();
      const confirmPattern = "**/edit-session/handoffs/*/confirm";
      let confirmDone;
      const holdConfirm = (route) => {
        confirmDone = releaseConfirm.promise.then(() => route.continue());
        return confirmDone;
      };
      const holdCanvas = async (route) => {
        if (route.request().method() === "POST" && (route.request().postData() ?? "").includes(editedTitle)) {
          await releaseCanvas.promise;
        }
        await route.continue();
      };
      const holdDraft = async (route) => {
        if (route.request().method() === "PUT" && (route.request().postData() ?? "").includes(draftText)) {
          await releaseDraft.promise;
        }
        await route.continue();
      };
      const canvasPattern = `**/creation/projects/${first.id}/commands`;
      const draftPattern = `**/creation/projects/${first.id}/assistant/draft`;
      await context.route(canvasPattern, holdCanvas);
      await context.route(draftPattern, holdDraft);
      await a.route(confirmPattern, holdConfirm);
      try {
        await renameNode(a, "Handoff node", editedTitle);
        await editorA.fill(draftText);
        const requestButton = preview1.root.getByRole("button", { name: copy.request });
        const polling = (r) => r.method() === "GET" && r.url().includes("/edit-session/handoffs/");
        const firstPoll = preview1.page.waitForRequest(polling);
        await requestButton.click();
        await Promise.all([canvasSeen, draftSeen]);
        await preview1.root.getByText(copy.preparing, { exact: true }).waitFor();
        const preparing = preview1.root.locator(".cw-handoff-status");
        for (const viewport of [{ width: 1280, height: 840 }, { width: 1440, height: 900 }]) {
          await preview1.page.setViewportSize(viewport);
          await preview1.page.evaluate(() => new Promise(requestAnimationFrame));
          const preparingMetrics = await preparing.evaluate((element) => {
            const text = element.querySelector("span") ?? element;
            const style = getComputedStyle(text);
            return {
              text: element.textContent,
              title: element.getAttribute("title"),
              scrollWidth: text.scrollWidth,
              clientWidth: text.clientWidth,
              textOverflow: style.textOverflow,
              visible: element.getBoundingClientRect().width > 0,
            };
          });
          assert.equal(preparingMetrics.text, copy.preparing);
          assert.equal(preparingMetrics.title, copy.preparing);
          assert.equal(preparingMetrics.visible, true);
          assert.equal(preparingMetrics.textOverflow, "ellipsis");
          assert.ok(preparingMetrics.scrollWidth <= preparingMetrics.clientWidth + 1,
            `${locale} @ ${viewport.width}x${viewport.height}: handoff preparing text must be fully readable, not clipped: ${JSON.stringify(preparingMetrics)}`);
        }
        await preview1.page.setViewportSize({ width: 1280, height: 840 });
        assert.equal(await a.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "edit");
        assert.equal(await preview1.page.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "preview");
        const confirmation = a.waitForRequest(confirmPattern);
        releaseCanvas.resolve();
        releaseDraft.resolve();
        const request = await confirmation;
        assert.equal(request.postDataJSON().accepted, true, request.postData());
        assert.equal(await preview1.page.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "preview");
        const owner = a.getByTestId("canvas-workspace");
        assert.equal(await owner.evaluate(element => element.inert), true);
        const frozenEditor = a.locator('#canvas-assistant [role="textbox"][contenteditable="true"]').first();
        const savedText = await frozenEditor.textContent();
        assert.ok(savedText.includes(draftText));
        await frozenEditor.focus();
        await a.keyboard.insertText("late edit");
        assert.equal(await frozenEditor.textContent(), savedText);
        assert.equal((await read("/api/creation/projects/" + first.id + "/assistant", partition)).draft, draftText);
        const status = await firstPoll;
        const canceled = await context.request.delete(status.url(), { headers: status.headers() });
        assert.ok(canceled.ok());
        await preview1.root.getByRole("alert").waitFor();
        const retryPoll = () => preview1.page.waitForRequest(r => polling(r) && r.url() !== status.url());
        const retry = retryPoll();
        await requestButton.click();
        await retry;
        await retryPoll();
        assert.equal(await owner.evaluate(element => element.inert), true);
      } finally {
        releaseConfirm.resolve();
        await confirmDone;
        await a.unroute(confirmPattern, holdConfirm);
        releaseCanvas.resolve();
        releaseDraft.resolve();
        await context.unroute(canvasPattern, holdCanvas);
        await context.unroute(draftPattern, holdDraft);
      }
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      const firstChat = await read(`/api/creation/projects/${first.id}/assistant`, partition);
      assert.equal(firstChat.draft, draftText, `${locale}: draft must be persisted before B edits`);
      const savedProject = await read(`/api/creation/projects/${first.id}`);
      assert.equal(savedProject.canvasItems.find((item) => item.id === first.itemId).title, editedTitle);
      await preview1.page.reload();
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await preview1.page.locator(".cw-node-title").filter({ hasText: editedTitle }).waitFor();
      const { editor: editorB } = await assistantEditor(preview1.page);
      await until(() => editorB.textContent(), (text) => (text ?? "").includes(draftText),
        "draft must remain after reload in the new editor");

      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').getByRole("button", { name: copy.request }).click();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      const lostConfirmation = a.waitForRequest(confirmPattern);
      let abortConfirmation = true;
      const abortOnce = async route => {
        if (!abortConfirmation) return route.continue();
        abortConfirmation = false;
        await route.abort("failed");
      };
      await a.route(confirmPattern, abortOnce);
      const cancellation = a.waitForResponse(response =>
        response.url().endsWith("/confirm") && response.request().postDataJSON().accepted === false);
      await preview1.root.getByRole("button", { name: copy.request }).click();
      const lost = await lostConfirmation;
      assert.equal(lost.postDataJSON().accepted, true);
      assert.equal((await cancellation).status(), 200);
      await a.unroute(confirmPattern, abortOnce);
      await preview1.root.getByRole("alert").waitFor();
      await until(() => a.getByTestId("canvas-workspace").evaluate(root => root.inert),
        inert => !inert, "the owner resumes input after the handoff is canceled");
      const replay = await context.request.fetch(lost);
      assert.equal((await replay.json()).mode, "edit", "late confirmation cannot revoke the resumed editor");
      assert.equal(await preview1.page.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "preview");
      const canvasBox = await a.locator(".cw-canvas-region").boundingBox();
      await a.mouse.move(canvasBox.x + canvasBox.width * 0.5, canvasBox.y + canvasBox.height * 0.75);
      await a.mouse.down();
      await until(() => a.getByTestId("canvas-workspace").getAttribute("data-canvas-interacting"),
        (value) => value === "true", "canvas interaction must be active");
      const busyButton = preview1.root.getByRole("button", { name: copy.request });
      await busyButton.click();
      const busyAlert = preview1.root.getByRole("alert");
      await busyAlert.waitFor();
      assert.ok((await busyAlert.innerText()).includes(copy.busy));
      assert.equal(await a.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "edit");
      for (const viewport of [{ width: 1280, height: 840 }, { width: 1320, height: 820 }, { width: 1440, height: 900 }]) {
        await preview1.page.setViewportSize(viewport);
        await preview1.page.evaluate(() => new Promise(requestAnimationFrame));
        const metrics = await preview1.root.evaluate((root) => {
          const status = root.querySelector(".cw-save-status");
          const alert = root.querySelector('.cw-project-heading [role="alert"]');
          const topbar = root.querySelector(".cw-topbar");
          const statusRect = status.getBoundingClientRect();
          const alertRect = alert.getBoundingClientRect();
          const topbarRect = topbar.getBoundingClientRect();
          return {
            statusText: status.textContent,
            statusScrollWidth: status.scrollWidth,
            statusClientWidth: status.clientWidth,
            statusVisible: statusRect.width > 0,
            alertScrollWidth: alert.scrollWidth,
            alertClientWidth: alert.clientWidth,
            alertVisible: alertRect.width > 0 && alertRect.height > 0,
            alertRight: alertRect.right,
            alertTop: alertRect.top,
            topbarRight: topbarRect.right,
            topbarBottom: topbarRect.bottom,
            viewportWidth: window.innerWidth,
          };
        });
        assert.equal(metrics.statusText, copy.mode);
        assert.equal(metrics.statusVisible, true,
          `${locale} @ ${viewport.width}x${viewport.height}: preview mode status must be visible: ${JSON.stringify(metrics)}`);
        assert.ok(metrics.statusScrollWidth <= metrics.statusClientWidth + 1,
          `${locale} @ ${viewport.width}x${viewport.height}: preview mode status must not be clipped: ${JSON.stringify(metrics)}`);
        assert.equal(metrics.alertVisible, true,
          `${locale} @ ${viewport.width}x${viewport.height}: busy alert must be visible: ${JSON.stringify(metrics)}`);
        assert.ok(metrics.alertScrollWidth <= metrics.alertClientWidth + 1,
          `${locale} @ ${viewport.width}x${viewport.height}: busy alert must wrap instead of clipping: ${JSON.stringify(metrics)}`);
        assert.ok(metrics.alertRight <= metrics.topbarRight + 1 && metrics.alertTop >= 0,
          `${locale} @ ${viewport.width}x${viewport.height}: busy alert must stay inside the top bar: ${JSON.stringify(metrics)}`);
      }
      await preview1.page.setViewportSize({ width: 1280, height: 840 });
      await preview1.page.evaluate(() => new Promise(requestAnimationFrame));
      await a.locator(".cw-toast").filter({ hasText: copy.keptBusy }).waitFor();
      await a.mouse.up();
      await until(() => a.getByTestId("canvas-workspace").getAttribute("data-canvas-interacting"),
        (value) => value !== "true", "canvas interaction must end");

      const pendingTitle = locale === "zh-CN" ? "正在改名的节点" : "Rename in progress";
      await a.locator(".cw-node-title").filter({ hasText: editedTitle }).dblclick();
      const titleInput = a.locator(".cw-node-title-input");
      await titleInput.fill(pendingTitle);
      const renameDecision = a.waitForRequest(confirmPattern);
      await busyButton.click();
      assert.equal((await renameDecision).postDataJSON().accepted, false, "do not discard an unfinished node title");
      await busyAlert.filter({ hasText: copy.busy }).waitFor();
      assert.equal(await titleInput.inputValue(), pendingTitle);
      await titleInput.press("Enter");
      await busyButton.click();
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      const renamed = await read(`/api/creation/projects/${first.id}`);
      assert.equal(renamed.canvasItems.find(item => item.id === first.itemId).title, pendingTitle);

      await a.getByRole("button", { name: copy.request }).click();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      ({ editor: editorA } = await assistantEditor(a));
      const failedDraft = locale === "zh-CN" ? "保存失败也要保留这句台词" : "Keep this draft even when saving fails";
      const failedTitle = locale === "zh-CN" ? "保存失败也要保留画布" : "Canvas kept after save failure";
      let failDraft = true;
      const failDraftRoute = async (route) => {
        if (route.request().method() === "PUT" && (route.request().postData() ?? "").includes(failedDraft) && failDraft)
          return route.fulfill({ status: 503, json: { detail: "simulated draft failure" } });
        return route.continue();
      };
      const failCanvasRoute = async (route) => {
        if (route.request().method() === "POST" && (route.request().postData() ?? "").includes(failedTitle) && failDraft)
          return route.fulfill({ status: 503, json: { detail: "simulated canvas failure" } });
        return route.continue();
      };
      await context.route(draftPattern, failDraftRoute);
      await context.route(canvasPattern, failCanvasRoute);
      await editorA.fill(failedDraft);
      await renameNode(a, pendingTitle, failedTitle);
      await a.waitForTimeout(60);
      const failButton = preview1.root.getByRole("button", { name: copy.request });
      await failButton.click();
      const failAlert = preview1.root.getByRole("alert");
      await failAlert.waitFor();
      assert.ok((await failAlert.innerText()).includes(copy.saveFailed),
        `${locale}: B must see the save failure reason: ${await failAlert.innerText()}`);
      assert.equal(await a.getByTestId("canvas-workspace").getAttribute("data-edit-mode"), "edit");
      await a.locator(".cw-toast").filter({ hasText: copy.keptFailed }).waitFor();
      await a.reload();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await a.locator(".cw-node-title").filter({ hasText: failedTitle }).waitFor();
      ({ editor: editorA } = await assistantEditor(a));
      await until(() => editorA.textContent(), (text) => (text ?? "").includes(failedDraft),
        "draft must be restored after reload following a failed handoff");
      failDraft = false;
      await context.unroute(draftPattern, failDraftRoute);
      await context.unroute(canvasPattern, failCanvasRoute);
      await failButton.click();
      await preview1.page.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      await until(() => read(`/api/creation/projects/${first.id}/assistant`, partition),
        (value) => value.draft === failedDraft, "retry after failure must save the draft");
      const retriedProject = await read(`/api/creation/projects/${first.id}`);
      assert.equal(retriedProject.canvasItems.find((item) => item.id === first.itemId).title, failedTitle);

      const late = await createProject(`Handoff late ${locale} ${crypto.randomUUID().slice(0, 8)}`);
      a = (await openEditor(`${base}/projects/${late.id}`)).page;
      const lateItemId = await addTextNode(a, late.id);
      const lateEditor = (await assistantEditor(a)).editor;
      const lateDraft = locale === "zh-CN" ? "旧窗口还没保存的输入" : "Late draft from the old window";
      const lateTitle = locale === "zh-CN" ? "旧窗口本地画布" : "Late canvas title";
      const latePattern = `**/creation/projects/${late.id}/assistant/draft`;
      const lateCanvasPattern = `**/creation/projects/${late.id}/commands`;
      const releaseLate = Promise.withResolvers();
      const isDraft = (r) => r.url().endsWith("/assistant/draft") && r.postData()?.includes(lateDraft);
      const isCanvas = (r) => r.url().endsWith("/commands") && r.postData()?.includes(lateTitle);
      const holdLate = async (route) => {
        if (isDraft(route.request()) || isCanvas(route.request())) await releaseLate.promise;
        await route.continue();
      };
      await a.route(latePattern, holdLate);
      await a.route(lateCanvasPattern, holdLate);
      const draftSent = a.waitForRequest(isDraft);
      const canvasSent = a.waitForRequest(isCanvas);
      await lateEditor.fill(lateDraft);
      await renameNode(a, "Handoff node", lateTitle);
      const [draftRequest, canvasRequest] = await Promise.all([draftSent, canvasSent]);
      const ownerHeaders = draftRequest.headers();
      const oldSession = ownerHeaders["x-opendirector-session"];
      const released = await fetch(api + "/api/creation/sessions/" + oldSession, {
        method: "DELETE",
        headers: {
          ...headers, "X-OpenDirector-Session": oldSession,
          "X-OpenDirector-Page": ownerHeaders["x-opendirector-page"],
          "X-OpenDirector-Client-Partition": partition,
        },
      });
      assert.ok(released.ok);
      const replacementHeaders = {
        ...headers,
        "X-OpenDirector-Client-Partition": partition,
        "X-OpenDirector-Session": crypto.randomUUID(),
      };
      const lateSessionResponse = await fetch(`${api}/api/creation/projects/${late.id}/edit-session`, {
        method: "POST",
        headers: replacementHeaders,
      });
      assert.ok(lateSessionResponse.ok);
      assert.equal((await lateSessionResponse.json()).mode, "edit");
      releaseLate.resolve();
      for (const stale of [draftRequest, canvasRequest]) {
        const response = await stale.response();
        if (!response) assert.match(stale.failure()?.errorText ?? "", /ABORTED|cancelled/i);
        const result = response ?? await context.request.fetch(stale);
        assert.equal(result.status(), 409, "old write must be rejected even if the browser canceled it");
      }
      await a.unroute(latePattern, holdLate);
      await a.unroute(lateCanvasPattern, holdLate);
      const latePreview = a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]');
      await latePreview.waitFor();
      await a.locator(".cw-node-title").filter({ hasText: lateTitle }).waitFor();
      const lateEditorInPreview = (await assistantEditor(a, false)).editor;
      await until(() => lateEditorInPreview.textContent(), (text) => (text ?? "").includes(lateDraft),
        "preview must keep the old window's unsaved draft");
      const lateServerChat = await read(`/api/creation/projects/${late.id}/assistant`, partition);
      assert.ok(!lateServerChat.draft.includes(lateDraft), "rejected old write must not overwrite server content");
      await a.reload();
      await a.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
      await a.locator(".cw-node-title").filter({ hasText: lateTitle }).waitFor();
      const reloadedLateEditor = (await assistantEditor(a, false)).editor;
      await until(() => reloadedLateEditor.textContent(), (text) => (text ?? "").includes(lateDraft),
        "preview reload must restore the locally kept draft");

      const otherPartition = await browser.newContext({ locale, viewport: { width: 1280, height: 840 } });
      await otherPartition.addInitScript((value) => {
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
        localStorage.setItem("opendirector.locale.v1", value);
      }, locale);
      try {
        const otherPage = await otherPartition.newPage();
        otherPage.setDefaultTimeout(20000);
        await otherPage.goto(`${base}/projects/${late.id}`);
        await otherPage.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
        await otherPage.locator(".cw-node-title").filter({ hasText: "Handoff node" }).waitFor();
        const otherEditor = (await assistantEditor(otherPage, false)).editor;
        await otherPage.waitForTimeout(300);
        assert.ok(!((await otherEditor.textContent()) ?? "").includes(lateDraft),
          `${locale}: another browser partition must not read this partition's draft`);
      } finally {
        await otherPartition.close();
      }
      const newerDraft = locale === "zh-CN" ? "新窗口已写入的台词" : "Newer line in the other window";
      const newerTitle = locale === "zh-CN" ? "新窗口的标题" : "Newer title in the other window";
      const path = "/api/creation/projects/" + late.id;
      const remote = await read(path);
      const item = remote.canvasItems.find((node) => node.id === lateItemId);
      const savedTitle = await fetch(api + path + "/commands", {
        method: "POST", headers: replacementHeaders,
        body: JSON.stringify({
          projectId: late.id, commandId: crypto.randomUUID(), type: "canvas.update",
          expectedVersions: [{ objectType: "canvas_item", id: item.id, revision: item.revision }],
          payload: { itemId: item.id, title: newerTitle },
        }),
      });
      assert.equal((await savedTitle.json()).status, "applied");
      const savedDraft = await fetch(api + path + "/assistant/draft", {
        method: "PUT", headers: replacementHeaders,
        body: JSON.stringify({ ...draftRequest.postDataJSON(), draft: newerDraft, draftContent: null }),
      });
      assert.ok(savedDraft.ok, await savedDraft.clone().text());
      await a.reload();
      await latePreview.waitFor();
      const conflict = a.locator("[data-chat-draft-conflict] textarea");
      await conflict.waitFor();
      assert.equal(await conflict.inputValue(), lateDraft);
      const serverEditor = (await assistantEditor(a, false)).editor;
      assert.ok((await serverEditor.textContent()).includes(newerDraft));
      await latePreview.getByRole("button", { name: copy.request }).click();
      const choices = a.locator(".cw-conflicts");
      await choices.getByText(lateTitle, { exact: true }).first().waitFor();
      await choices.getByText(newerTitle, { exact: true }).first().waitFor();
      await choices.locator("label").filter({ hasText: newerTitle }).click();
      await choices.getByRole("button").click();
      await choices.waitFor({ state: "hidden" });
      await a.locator("[data-chat-draft-restore]").waitFor();
      assert.equal((await read(path + "/assistant", partition)).draft, newerDraft);
      assert.equal((await read(path)).canvasItems.find((node) => node.id === item.id).title, newerTitle);
      await a.locator("[data-chat-draft-restore]").click();
      await until(() => read(path + "/assistant", partition), value => value.draft === lateDraft,
        "the old line may be saved only after choosing it");
      const writers = await createProject(`Handoff tab writers ${locale} ${crypto.randomUUID().slice(0, 8)}`);
      const staleTab = (await openEditor(`${base}/projects/${writers.id}`)).page;
      const writerDraftPattern = `**/creation/projects/${writers.id}/assistant/draft`;
      const staleDraft = locale === "zh-CN" ? "旧标签页自己的草稿" : "The stale tab keeps its own draft";
      const ownerDraft = locale === "zh-CN" ? "新标签页自己的草稿" : "The new owner tab keeps its own draft";
      const releaseWriterDrafts = Promise.withResolvers();
      const writerRoutes = [];
      const holdWriterDraft = async (route) => {
        if (route.request().method() !== "PUT") return route.continue();
        const draftText = route.request().postDataJSON()?.draft;
        if (draftText !== staleDraft && draftText !== ownerDraft) return route.continue();
        const handled = releaseWriterDrafts.promise
          .then(() => route.fulfill({ status: 503, json: { detail: "simulated draft failure" } }))
          .catch(() => {});
        writerRoutes.push(handled);
        await handled;
      };
      let ownerTab;
      try {
        await context.route(writerDraftPattern, holdWriterDraft);
        const staleEditor = (await assistantEditor(staleTab)).editor;
        const staleSave = staleTab.waitForRequest(r => r.method() === "PUT" && r.postDataJSON()?.draft === staleDraft);
        await staleEditor.fill(staleDraft);
        const staleRequest = await staleSave;
        const staleHeaders = staleRequest.headers();
        const oldSession = staleHeaders["x-opendirector-session"];
        const writersPartition = await partitionFor(staleTab);
        const released = await fetch(api + "/api/creation/sessions/" + oldSession, {
          method: "DELETE",
          headers: {
            ...headers, "X-OpenDirector-Session": oldSession,
            "X-OpenDirector-Page": staleHeaders["x-opendirector-page"],
            "X-OpenDirector-Client-Partition": writersPartition,
          },
        });
        if (!released.ok) assert.fail(await released.text());
        const replacementSession = crypto.randomUUID();
        const replacementHeaders = {
          ...headers,
          "X-OpenDirector-Session": replacementSession,
          "X-OpenDirector-Client-Partition": writersPartition,
        };
        const ownerSession = await fetch(`${api}/api/creation/projects/${writers.id}/edit-session`, {
          method: "POST", headers: replacementHeaders,
        });
        if (!ownerSession.ok) assert.fail(await ownerSession.text());
        assert.equal((await ownerSession.json()).mode, "edit");
        const ownerOpened = context.waitForEvent("page");
        await staleTab.evaluate(() => { window.open("about:blank", "_blank"); });
        ownerTab = await ownerOpened;
        ownerTab.setDefaultTimeout(20000);
        await ownerTab.evaluate((session) => {
          sessionStorage.setItem("opendirector.session.v1", session);
        }, replacementSession);
        await ownerTab.goto(`${base}/projects/${writers.id}`);
        await ownerTab.getByText(copy.saved, { exact: true }).waitFor({ state: "attached" });
        await ownerTab.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
        const writerIds = await Promise.all([staleTab, ownerTab].map((page) => page.evaluate(
          () => sessionStorage.getItem("opendirector.chatDraftWriter.v1"),
        )));
        assert.ok(writerIds[0] && writerIds[1], `${locale}: both tabs must have a writer identity`);
        assert.notEqual(writerIds[0], writerIds[1],
          `${locale}: an opener-created tab must not reuse its opener's copied writer identity`);
        const ownerEditor = (await assistantEditor(ownerTab)).editor;
        const ownerSave = ownerTab.waitForRequest(r => r.method() === "PUT" && r.postDataJSON()?.draft === ownerDraft);
        await ownerEditor.fill(ownerDraft);
        await ownerSave;
        const writerBackups = () => ownerTab.evaluate((projectId) => Object.keys(localStorage)
          .filter(key => key.includes(projectId) && key.includes("opendirector.chatDraft.v1")).sort(), writers.id);
        const backupKeys = await writerBackups();
        assert.equal(backupKeys.length, 2,
          `${locale}: tabs in one partition must keep separate recovery records`);
        releaseWriterDrafts.resolve();
        await Promise.allSettled(writerRoutes);
        await staleTab.reload();
        await staleTab.locator('[data-testid="canvas-workspace"][data-edit-mode="preview"]').waitFor();
        const restoredStale = (await assistantEditor(staleTab, false)).editor;
        await until(() => restoredStale.textContent(), text => (text ?? "").includes(staleDraft),
          `${locale}: stale tab must restore its own draft after reload`);
        await staleTab.goto("about:blank");
        await ownerTab.reload();
        await ownerTab.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
        const restoredOwner = (await assistantEditor(ownerTab)).editor;
        await until(() => restoredOwner.textContent(), text => (text ?? "").includes(ownerDraft),
          `${locale}: new owner tab must restore its own draft after reload`);
        assert.deepEqual(await writerBackups(), backupKeys, `${locale}: both writer backups must survive reload`);
        const unsavedWriterChat = await read(`/api/creation/projects/${writers.id}/assistant`, writersPartition);
        assert.equal(unsavedWriterChat.draft, "");
      } finally {
        releaseWriterDrafts.resolve();
        await Promise.allSettled(writerRoutes);
        await context.unroute(writerDraftPattern, holdWriterDraft);
        await staleTab.close();
        if (ownerTab) await ownerTab.close();
      }

      const chat = await createProject(`Handoff older line ${locale} ${crypto.randomUUID().slice(0, 8)}`);
      const { page: chatPage, editor: chatEditor } = await openEditor(`${base}/projects/${chat.id}`);
      try {
        const saved = locale === "zh-CN" ? "已保存的台词" : "Saved line";
        const earlier = locale === "zh-CN" ? "较早的台词" : "Earlier line";
        const latest = locale === "zh-CN" ? "最后一句未备份的台词" : "Last line that exceeds the quota";
        const path = `/api/creation/projects/${chat.id}/assistant`;
        const readLine = async () => (await read(path, partition)).draft;
        await chatEditor.fill(saved);
        await until(readLine, line => line === saved, "seed saved draft");
        let offline = true;
        const writes = [];
        await chatPage.route(`**${path}/draft`, route => {
          if (route.request().method() !== "PUT") return route.continue();
          if (offline) return route.fulfill({ status: 503, json: { detail: "simulated draft failure" } });
          writes.push(route.request().postDataJSON().draft);
          return route.continue();
        });
        const failSave = async text => {
          const rejected = chatPage.waitForResponse(r => r.url().endsWith(path + "/draft") &&
            r.request().postDataJSON()?.draft === text && r.status() === 503);
          await chatEditor.fill(text);
          await rejected;
          assert.equal(await readLine(), saved);
        };
        await failSave(earlier);
        await chatPage.evaluate(() => {
          const original = Storage.prototype.setItem;
          Storage.prototype.setItem = function(key, value) {
            if (this === localStorage && key.startsWith("opendirector.chatDraft."))
              throw new DOMException("quota exceeded", "QuotaExceededError");
            return original.call(this, key, value);
          };
        });
        await failSave(latest);
        await chatPage.locator("[data-chat-draft-storage-error]").waitFor();
        chatPage.on("request", r => { if (r.isNavigationRequest()) offline = false; });
        await chatPage.reload();
        const conflict = chatPage.locator("[data-chat-draft-conflict]");
        await conflict.getByText(copy.staleDraft, { exact: false }).waitFor();
        assert.equal(await conflict.locator("textarea").inputValue(), earlier);
        assert.ok((await chatEditor.textContent()).includes(saved));
        await chatPage.waitForTimeout(500);
        assert.deepEqual(writes, []);
        assert.equal(await readLine(), saved);
        await conflict.locator("[data-chat-draft-restore]").click();
        await until(readLine, line => line === earlier, "persist the chosen local draft");
        await chatPage.reload();
        const restored = (await assistantEditor(chatPage)).editor;
        await until(() => restored.textContent(), text => text?.includes(earlier), "reload the restored line");
        assert.ok(!await conflict.isVisible());
      } finally {
        await chatPage.close();
      }

      for (const action of ["restoreBackup", "discardBackup"]) {
        const staleBackup = await createProject(`Handoff stale backup ${locale} ${crypto.randomUUID().slice(0, 8)}`);
        const stalePage = (await openEditor(`${base}/projects/${staleBackup.id}`)).page;
        try {
          const nodeId = await addTextNode(stalePage, staleBackup.id);
          const readTitle = async () => (await read(`/api/creation/projects/${staleBackup.id}`))
            .canvasItems.find(item => item.id === nodeId).title;
          const olderTitle = locale === "zh-CN" ? "较早的本地画布备份" : "Earlier local canvas backup";
          const newerTitle = locale === "zh-CN"
            ? "较新的画布修改因存储配额未能备份"
            : "Newer canvas edit that exceeded local storage quota";
          const staleCanvasPattern = `**/creation/projects/${staleBackup.id}/commands`;
          let failedSave;
          let writes = 0;
          await stalePage.route(staleCanvasPattern, route => {
            const request = route.request();
            if (request.method() !== "POST") return route.continue();
            if (!failedSave || (request.headers()["x-opendirector-page"] === failedSave.page &&
                request.postData() === failedSave.body))
              return route.fulfill({ status: 503, json: { detail: "simulated canvas failure" } });
            writes++;
            return route.continue();
          });
          const failRename = async (current, next) => {
            const rejected = stalePage.waitForResponse(r => r.url().endsWith(`/${staleBackup.id}/commands`) &&
              r.request().postData()?.includes(next) && r.status() === 503);
            await renameNode(stalePage, current, next);
            return (await rejected).request();
          };
          await failRename("Handoff node", olderTitle);
          await until(() => canvasDraftBackup(stalePage),
            value => value.includes(olderTitle) && value.includes('"stale":false'),
            `${locale}: the earlier canvas backup must be stored before the quota failure`);
          const blockMarker = action === "discardBackup";
          await stalePage.evaluate((marker) => {
            const original = Storage.prototype.setItem;
            Storage.prototype.setItem = function(key, value) {
              if (this === window.sessionStorage && String(key).includes("canvasDraft") &&
                  (!marker || String(value).includes(marker)))
                throw new DOMException("quota exceeded", "QuotaExceededError");
              return original.call(this, key, value);
            };
          }, blockMarker ? null : newerTitle);
          const latest = await failRename(olderTitle, newerTitle);
          failedSave = { page: latest.headers()["x-opendirector-page"], body: latest.postData() };
          assert.ok(failedSave.page && failedSave.body);
          await stalePage.locator(".cw-toast").filter({ hasText: copy.canvasStorageFailed }).waitFor();
          const keptBackup = await canvasDraftBackup(stalePage);
          assert.ok(keptBackup.includes(olderTitle), `${locale}: the earlier canvas backup must remain stored`);
          assert.equal(JSON.parse(keptBackup).stale, !blockMarker);
          assert.ok(!keptBackup.includes(newerTitle), `${locale}: the failed newer backup must not replace the earlier one`);
          assert.equal(await readTitle(), "Handoff node");
          const decision = stalePage.getByRole("dialog", { name: copy.staleBackup });
          const title = stalePage.locator(".cw-node-title");
          for (let reload = 0; reload < 2; reload++) {
            await stalePage.reload();
            await stalePage.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
            await stalePage.waitForTimeout(1100);
            assert.equal(writes, 0, `${locale}: an older backup must wait for a decision`);
            assert.equal(await readTitle(), "Handoff node");
            assert.equal(await canvasDraftBackup(stalePage), keptBackup);
            await decision.waitFor();
            await stalePage.keyboard.press("Escape");
            assert.ok(await decision.isVisible());
            await title.filter({ hasText: "Handoff node" }).waitFor();
            assert.equal(await title.filter({ hasText: olderTitle }).count(), 0);
          }
          const restore = action === "restoreBackup";
          const restoreButton = decision.getByRole("button", { name: copy.restoreBackup, exact: true });
          const discardButton = decision.getByRole("button", { name: copy.discardBackup, exact: true });
          assert.ok(await restoreButton.evaluate(button => button === document.activeElement));
          const style = button => button.evaluate(el => getComputedStyle(el).backgroundColor);
          assert.notEqual(await style(restoreButton), await style(discardButton));
          if (restore) await stalePage.keyboard.press("Enter");
          else await discardButton.click();
          await decision.waitFor({ state: "hidden" });
          const expected = restore ? olderTitle : "Handoff node";
          await title.filter({ hasText: expected }).waitFor();
          await until(() => canvasDraftBackup(stalePage), value => value === "", `${locale}: clear resolved backup`);
          if (!restore) await stalePage.waitForTimeout(1200);
          assert.equal(await readTitle(), expected);
          await stalePage.reload();
          await stalePage.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
          await title.filter({ hasText: expected }).waitFor();
          if (!restore) await stalePage.waitForTimeout(1200);
          assert.equal(await readTitle(), expected);
          assert.equal(writes, restore ? 1 : 0);
          assert.equal(await canvasDraftBackup(stalePage), "");
          assert.ok(!await decision.isVisible());
        } finally {
          await stalePage.close();
        }
      }

      const timeline = await createProject(`Handoff timeline ${locale} ${crypto.randomUUID().slice(0, 8)}`);
      const { page: creator } = await openEditor(`${base}/projects/${timeline.id}`);
      const requester = await openPreview(creator);
      const releaseTimeline = Promise.withResolvers();
      const timelineCommands = [];
      try {
        await creator.getByTestId("workspace-mode-agent").click();
        await creator.locator("[data-chat-project-assets]").click();
        await creator.route(`**/creation/projects/${timeline.id}/commands`, async route => {
          timelineCommands.push(route.request().postDataJSON());
          await releaseTimeline.promise;
          await route.continue();
        });
        await creator.locator("[data-create-timeline]").click();
        await until(() => timelineCommands.length, count => count > 0, "timeline save started");
        const item = timelineCommands[0].payload.operations.find(op => op.type === "canvas.show").payload.item;
        assert.equal(item.kind, "timeline");
        const decision = creator.waitForRequest(confirmPattern);
        await requester.root.getByRole("button", { name: copy.request }).click();
        assert.deepEqual((await decision).postDataJSON(), { accepted: false, reason: "busy" });
        await requester.root.getByRole("alert").filter({ hasText: copy.busy }).waitFor();
        releaseTimeline.resolve();
        await creator.locator(".cw-timeline-dialog").waitFor();
        const saved = await read(`/api/creation/projects/${timeline.id}`);
        assert.deepEqual(saved.canvasItems.map(node => [node.id, node.visible]), [[item.id, true]]);
        assert.deepEqual(saved.editorDocuments.map(doc => doc.id), [item.binding.objectRef.id]);
        assert.ok(await requester.root.isVisible());
        await requester.page.close();
        await creator.reload();
        await creator.locator('[data-testid="canvas-workspace"][data-edit-mode="edit"]').waitFor();
        await creator.getByTestId("workspace-mode-canvas").click();
        await creator.locator(`.react-flow__node[data-id="${item.id}"]`).waitFor();
        assert.equal(timelineCommands.length, 1, "handoff must not undo the explicit save");
      } finally {
        releaseTimeline.resolve();
        if (!requester.page.isClosed()) await requester.page.close();
        await creator.close();
      }
      console.log(`PASS ${locale}: save-before-handoff, busy, timeline creation, failure recovery, late 409, partition isolation, stale backup and explicit conflict choices`);
    } finally {
      await context.close();
    }
  }
} finally {
  await browser.close();
}
