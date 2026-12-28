import test from "node:test";
import assert from "node:assert/strict";
import { mkdir, mkdtemp } from "node:fs/promises";
import { join } from "node:path";
import { launchBrowser } from "../engine.mjs";
import { checkBadge } from "../brand_badge.mjs";
import { createHash } from "node:crypto";
import { addCanvasNode } from "../canvas_creation.mjs";
import { createServer } from "node:http";
import { once } from "node:events";

test("happywan", async () => {
  const web = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
  const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
  const captureRoot = process.env.CREATION_SCREENSHOTS;
  const modelId = "happywan-prime";
  const headers = {
    "X-OpenDirector-Request": "1",
    "Content-Type": "application/json",
  };
  async function call(path, body, method = body ? "POST" : "GET") {
    const response = await fetch(api + path, {
      headers,
      method,
      body: JSON.stringify(body),
    });
    assert.ok(response.ok, await response.clone().text());
    return response.status === 204 ? null : response.json();
  }

  const health = await call("/api/creation-test-health");
  assert.ok(health.isolated && health.provider === "fixture");
  let output;
  if (captureRoot) {
    await mkdir(captureRoot, { recursive: true });
    output = await mkdtemp(join(captureRoot, "happywan-"));
    console.log("HappyWan captures", output);
  }
  const browser = await launchBrowser();
  try {
    const protocol = "happywan_video";
    for (const locale of ["en-US", "zh-CN"]) {
      const en = locale === "en-US";
      for (const model of await call("/api/model-configs")) {
        if (model.protocol === protocol)
          await call(`/api/model-configs/${model.id}`, undefined, "DELETE");
      }
      const savedOrigin = "https://ws-saved.cn-beijing.maas.aliyuncs.com";
      const savedUrl = savedOrigin + (en ? ":443/api/v1/" : "");
      await call("/api/model-configs/batch", {
        kind: "video", url: savedUrl, modelIds: ["happywan"], apiKey: "fixture-saved",
        protocol, connectionType: "api", authMode: "bearer",
      });
      const projectId = crypto.randomUUID();
      const path = `/api/creation/projects/${projectId}`;
      await call(path + "/commands", {
        commandId: crypto.randomUUID(),
        projectId,
        type: "project.create",
        payload: { name: `HappyWan ${locale} ${projectId.slice(0, 6)}` },
      });
      const viewport = { width: 1440, height: 960 };
      const page = await browser.newPage({
        locale,
        viewport,
        ...(output && {
          recordVideo: { dir: output, size: viewport },
        }),
      });
      page.setDefaultTimeout(30000);
      page.setDefaultNavigationTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => {
        console.error(error.message);
        errors.push(error.message);
      });
      await page.addInitScript((language) => {
        localStorage.setItem("opendirector.locale.v1", language);
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      }, locale);
      const button = (name) => page.getByRole("button", { name, exact: true });
      const saved = () =>
        page
          .getByText(en ? "Saved on this device" : "已保存到本机", {
            exact: true,
          })
          .waitFor();
      const capture = (name) =>
        output &&
        page.screenshot({
          path: join(output, `${protocol}-${name}-${locale}.png`),
        });
      await page.goto(`${web}/ai-tool/ai-canvas/${projectId}?creation=unified`);
      await saved();
      await button(en ? "Settings" : "设置").click();
      await button(en ? "Model connections" : "模型接入").click();
      await page
        .locator(".cw-model-setup-row")
        .filter({ hasText: en ? "Video model" : "视频模型" })
        .getByRole("button")
        .click();
      const savedService = page.locator(".cw-model-service").filter({ hasText: "ws-saved" });
      await savedService.getByRole("button", { name: en ? "Manage" : "管理", exact: true }).click();
      const save = button(en ? "Save service" : "保存服务");
      const savedBase = page.getByLabel("Base URL", { exact: true });
      assert.equal(await savedBase.inputValue(), savedUrl);
      assert.ok(await save.isEnabled());
      await savedBase.fill(savedOrigin.replace("ws-saved", "ws-different"));
      assert.ok(await save.isDisabled());
      await savedBase.fill(savedOrigin + "/compatible-mode/v1");
      assert.equal(await page.getByLabel("API Key", { exact: true }).inputValue(), "");
      await save.click();
      await button(en ? "Add service" : "添加服务").waitFor();
      assert.ok((await call("/api/model-configs")).some((item) => item.url === savedUrl));
      await button(en ? "Add service" : "添加服务").click();
      await page
        .getByRole("combobox", {
          name: en ? "Provider" : "提供商",
          exact: true,
        })
        .click();

      await page
        .getByRole("option", {
          name: en ? "Alibaba Cloud Model Studio (Beijing)" : "阿里云百炼（北京）",
          exact: true,
        })
        .click();
      const base = page.getByLabel("Base URL", { exact: true });
      const key = page.getByLabel("API Key", { exact: true });
      const endpoint = page.locator(".cw-model-connection-details input[readonly]");
      const singapore = "https://ws-test.ap-southeast-1.maas.aliyuncs.com";
      await page.getByText(en ? "Using the default Alibaba Cloud Model Studio (Beijing) address" : "已使用阿里云百炼（北京）默认地址", { exact: true }).waitFor();
      await base.fill("https://dashscope-intl.aliyuncs.com/compatible-mode/v1");
      await page.getByText(en ? "Using the default Alibaba Cloud Model Studio (Singapore) address" : "已使用阿里云百炼（新加坡）默认地址", { exact: true }).waitFor();
      assert.equal(await endpoint.inputValue(), "https://dashscope-intl.aliyuncs.com/api/v1",
        "canonical media requests display the native Model Studio endpoint");
      const canonicalKeyLink = page.getByRole("link", {
        name: en ? "Get the Model Studio Base URL and API key (Singapore)" : "获取百炼 Base URL 和 API Key（新加坡）",
        exact: true,
      });
      await canonicalKeyLink.waitFor();
      assert.equal(
        await canonicalKeyLink.getAttribute("href"),
        "https://bailian.console.aliyun.com/ap-southeast-1/model/settings/api-key",
      );
      await base.fill("https://dashscope.aliyuncs.com/compatible-mode/v1");
      assert.equal(await endpoint.inputValue(), "https://dashscope.aliyuncs.com/api/v1",
        "Beijing canonical media requests display the native Model Studio endpoint");
      await key.fill("before-url");
      await base.fill("https://dashscope-intl.aliyuncs.com/compatible-mode/v1");
      assert.equal(await key.inputValue(), "", "switching canonical Beijing to Singapore clears the key");
      await page.getByText(en ? "Using the default Alibaba Cloud Model Studio (Singapore) address" : "已使用阿里云百炼（新加坡）默认地址", { exact: true }).waitFor();
      await key.fill("intl-only");
      await base.fill(singapore + "/compatible-mode/v1");
      await page.getByText(en ? "Detected workspace ws-test · Singapore" : "已识别工作空间 ws-test · 新加坡").waitFor();
      assert.equal(await key.inputValue(), "intl-only", "canonical key carries into the same workspace region");
      assert.equal(await endpoint.inputValue(), singapore + "/api/v1");
      assert.equal(
        await page.getByRole("link", {
          name: en ? "Get the Model Studio Base URL and API key (Singapore)" : "获取百炼 Base URL 和 API Key（新加坡）",
        }).getAttribute("href"),
        "https://bailian.console.aliyun.com/ap-southeast-1/model/settings/api-key",
      );
      await base.fill(singapore + "/apps/anthropic");
      assert.equal(await key.inputValue(), "intl-only");
      await base.fill("https://dashscope.aliyuncs.com/compatible-mode/v1");
      await key.fill("beijing-only");
      await base.fill(singapore + "/compatible-mode/v1");
      assert.equal(await key.inputValue(), "", "switching canonical Beijing to Singapore workspace clears the key");
      assert.equal(await endpoint.inputValue(), singapore + "/api/v1");
      await base.fill("https://dashscope-intl.aliyuncs.com/compatible-mode/v1");
      await key.fill("singapore-only");
      await base.fill("https://ws-fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1");
      assert.equal(await key.inputValue(), "", "switching canonical Singapore to Beijing workspace clears the key");
      assert.equal(await endpoint.inputValue(), "https://ws-fixture.cn-beijing.maas.aliyuncs.com/api/v1");
      await base.fill("https://dashscope.aliyuncs.com/compatible-mode/v1");
      await key.fill("before-url");
      await base.fill(singapore + ".example.com/compatible-mode/v1");
      assert.equal(await base.getAttribute("aria-invalid"), "true");
      assert.equal(await endpoint.inputValue(), "");
      assert.ok(await button(en ? "Save service" : "保存服务").isDisabled());
      await base.fill("https://ws-fixture.ap-southeast-1.maas.aliyuncs.com");
      assert.equal(await key.inputValue(), "");
      await key.fill("singapore-only");
      await base.fill("https://ws-fixture.cn-beijing.maas.aliyuncs.com/compatible-mode/v1");
      assert.equal(await key.inputValue(), "");
      assert.equal(await endpoint.inputValue(), "https://ws-fixture.cn-beijing.maas.aliyuncs.com/api/v1");
      const keyLink = page.getByRole("link", {
        name: en ? "Get the Model Studio Base URL and API key (Beijing)" : "获取百炼 Base URL 和 API Key（北京）",
        exact: true,
      });
      await keyLink.waitFor();
      assert.equal(
        await keyLink.getAttribute("href"),
        "https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key",
      );
      assert.equal(await keyLink.getAttribute("target"), "_blank");
      assert.equal(await keyLink.getAttribute("rel"), "noopener noreferrer");
      assert.equal(
        await key.getAttribute("aria-describedby"),
        await keyLink.locator("..").getAttribute("id"),
      );
      await key.fill("fixture-happywan");
      await page.getByRole("checkbox", { name: modelId, exact: true }).check();
      await capture("provider");
      await button(en ? "Save service" : "保存服务").click();
      await button(en ? "Add service" : "添加服务").waitFor();
      await button(en ? "Close settings" : "关闭设置").click();
      const model = (await call("/api/model-configs")).find(
        (item) => item.protocol === protocol && item.modelId === modelId,
      );
      assert.equal(model.modelId, modelId);

      assert.equal(
        model.url,
        "https://ws-fixture.cn-beijing.maas.aliyuncs.com/api/v1",
      );
      const itemId = await page.evaluate(
        async ({ projectId, modelConfigId }) => {
          const { creationClient } =
            await import("/src/backend/creationClient.ts");
          const client = creationClient(projectId);
          await client.refresh();
          const id = crypto.randomUUID(),
            itemId = crypto.randomUUID();
          const receipt = await client.command("canvas.createGeneration", {
            spec: {
              id,
              projectId,
              kind: "video",
              purpose: "generation",
              modelConfigId,
              prompt: "A red train races across a snowy viaduct at dusk. A bird made of sparks rises from the steam and lights the treetops.",
              parameters: {
                videoMode: "first_frame",
                resolution: "1080P",
                durationSeconds: 4,
                aspectRatio: "16:9",
              },
            },
            item: {
              id: itemId,
              projectId,
              kind: "video",
              position: { x: 200, y: 100 },
              binding: { role: "generation", objectRef: { id } },
            },
          });
          if (receipt.status !== "applied") throw Error(JSON.stringify(receipt));
          return itemId;
        },
        { projectId, modelConfigId: model.id },
      );
      const node = page.locator(`.react-flow__node[data-id="${itemId}"]`);
      async function completed() {
        const deadline = Date.now() + 25000;
        for (;;) {
          const snapshot = await call(path);
          for (const job of snapshot.jobs)
            assert.notEqual(job.status, "failed", JSON.stringify(job.error));
          if (snapshot.results.length === 1) return snapshot;
          assert.ok(Date.now() < deadline, JSON.stringify(snapshot.jobs));
          await new Promise((resolve) => setTimeout(resolve, 150));
        }
      }
      await page.reload();
      await node.click();

      await button(en ? "Generation settings" : "生成参数").click();
      const four = page.getByText("4K", { exact: true });
      await four.click();
      await button("17:9").click();
      await page.getByRole("checkbox", { name: "HDR" }).check();
      await capture("settings");
      await button(en ? "Close settings" : "关闭参数").click();
      await button(en ? "Generate" : "提交生成").click();
      const [job] = (await completed()).jobs;
      assert.ok(job.externalTaskId && job.adopted);
      await page.reload();
      await saved();
      const video = node.locator("video[poster]");
      await video.waitFor();
      await node.hover();
      await page.waitForFunction(
        (element) => element.currentTime > 0.1 && element.videoWidth === 320,
        await video.elementHandle(),
      );
      const snapshot = await call(path);
      assert.equal(snapshot.jobs.length, 1);
      assert.equal(
        snapshot.generationSpecs[0].currentResultId,
        snapshot.results[0].id,
      );
      const params = snapshot.generationSpecs[0].parameters;
      assert.equal(params.dynamicRange, "hdr");
      await capture("result");
      assert.deepEqual(errors, []);
      await page.close();
      console.log(protocol, locale, "passed");
    }
  } finally {
    await browser.close();
  }
});

test("runninghub", async () => {
  const web = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
  const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
  const captureRoot = process.env.CREATION_SCREENSHOTS;
  const modelId = "kling-v4.5-preview";
  const headers = {
    "X-OpenDirector-Request": "1",
    "Content-Type": "application/json",
  };
  async function call(path, body, method = body ? "POST" : "GET") {
    const response = await fetch(api + path, {
      headers,
      method,
      body: JSON.stringify(body),
    });
    assert.ok(response.ok, await response.clone().text());
    return response.status === 204 ? null : response.json();
  }

  const health = await call("/api/creation-test-health");
  assert.ok(health.isolated && health.provider === "fixture");
  let output;
  if (captureRoot) {
    await mkdir(captureRoot, { recursive: true });
    output = await mkdtemp(join(captureRoot, "runninghub-"));
    console.log("RunningHub captures", output);
  }
  const browser = await launchBrowser();
  try {
    for (const locale of ["en-US", "zh-CN"]) {
      const en = locale === "en-US";
      for (const model of await call("/api/model-configs")) {
        if (model.protocol === "runninghub")
          await call(`/api/model-configs/${model.id}`, undefined, "DELETE");
      }
      const projectId = crypto.randomUUID();
      const path = `/api/creation/projects/${projectId}`;
      await call(path + "/commands", {
        commandId: crypto.randomUUID(),
        projectId,
        type: "project.create",
        payload: { name: `RunningHub ${locale} ${projectId.slice(0, 6)}` },
      });
      const viewport = { width: 1440, height: 960 };
      const page = await browser.newPage({
        locale,
        viewport,
        ...(output && {
          recordVideo: { dir: output, size: viewport },
        }),
      });
      page.setDefaultTimeout(30000);
      page.setDefaultNavigationTimeout(90000);
      const errors = [];
      page.on("pageerror", (error) => {
        console.error(error.message);
        errors.push(error.message);
      });
      await page.addInitScript((language) => {
        localStorage.setItem("opendirector.locale.v1", language);
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      }, locale);
      const button = (name) => page.getByRole("button", { name, exact: true });
      const saved = () =>
        page
          .getByText(en ? "Saved on this device" : "已保存到本机", {
            exact: true,
          })
          .waitFor();
      const capture = (name) =>
        output && page.screenshot({ path: join(output, `${name}-${locale}.png`) });
      await page.goto(`${web}/ai-tool/ai-canvas/${projectId}?creation=unified`);
      await saved();
      await button(en ? "Settings" : "设置").click();
      await button(en ? "Model connections" : "模型接入").click();
      await page
        .locator(".cw-model-setup-row")
        .filter({ hasText: en ? "Video model" : "视频模型" })
        .getByRole("button")
        .click();
      await button(en ? "Add service" : "添加服务").click();
      await page
        .getByRole("combobox", { name: en ? "Provider" : "提供商", exact: true })
        .click();
      const provider = page.getByRole("option", { name: "RunningHub", exact: true });
      const logo = '.cw-model-logo[title="RunningHub"]';
      await checkBadge(provider.locator(logo), "RH");
      await capture("provider-list");
      await provider.click();
      await checkBadge(page.locator(".cw-provider-trigger").locator(logo), "RH");
      const key = page.getByLabel("API Key", { exact: true });
      const help = page.getByRole("link", {
        name: en ? "Get a RunningHub API key" : "获取 RunningHub API Key",
      });
      assert.equal(await help.getAttribute("href"), "https://www.runninghub.cn/call-api/bill-task?tab=keys&type=shared");
      assert.equal(await help.getAttribute("target"), "_blank");
      const description = await key.evaluate((input) =>
        document.getElementById(input.getAttribute("aria-describedby"))?.textContent,
      );
      assert.match(description, en ? /Enterprise Shared/ : /企业级-共享/);
      await capture("key-help");
      await key.fill("runninghub-browser-fixture");
      const option = page.getByRole("checkbox", { name: modelId, exact: true });
      await option.check();
      const row = page.locator(".cw-model-option").filter({ has: option });
      await row.locator(".cw-model-row-toggle").click();
      await row
        .getByText("480P / 1080P", { exact: true })
        .scrollIntoViewIfNeeded();
      await capture("provider");
      await button(en ? "Save service" : "保存服务").click();
      await button(en ? "Add service" : "添加服务").waitFor();
      await button(en ? "Close settings" : "关闭设置").click();
      const model = (await call("/api/model-configs")).find(
        (item) => item.protocol === "runninghub",
      );
      assert.equal(model.modelId, modelId);
      assert.equal(model.url, "https://www.runninghub.cn/openapi/v2");
      const itemId = await page.evaluate(
        async ({ projectId, modelConfigId }) => {
          const { creationClient } =
            await import("/src/backend/creationClient.ts");
          const client = creationClient(projectId);
          await client.refresh();
          const id = crypto.randomUUID(),
            itemId = crypto.randomUUID();
          const receipt = await client.command("canvas.createGeneration", {
            spec: {
              id,
              projectId,
              kind: "video",
              purpose: "generation",
              modelConfigId,
              prompt: "Moving color chart",
              parameters: {
                videoMode: "first_frame",
                resolution: "480P",
                durationSeconds: 3,
                aspectRatio: "16:9",
              },
            },
            item: {
              id: itemId,
              projectId,
              kind: "video",
              position: { x: 200, y: 100 },
              binding: { role: "generation", objectRef: { id } },
            },
          });
          if (receipt.status !== "applied") throw Error(JSON.stringify(receipt));
          return itemId;
        },
        { projectId, modelConfigId: model.id },
      );
      const node = page.locator(`.react-flow__node[data-id="${itemId}"]`);
      const history = button(en ? "Generation history" : "生成历史");
      async function completed(count, currentId) {
        const deadline = Date.now() + 25000;
        for (;;) {
          const snapshot = await call(path);
          for (const job of snapshot.jobs)
            assert.notEqual(job.status, "failed", JSON.stringify(job.error));
          if (
            snapshot.results.length === count &&
            (!currentId ||
              snapshot.generationSpecs[0].currentResultId === currentId)
          )
            return snapshot;
          assert.ok(Date.now() < deadline, JSON.stringify(snapshot.jobs));
          await new Promise((resolve) => setTimeout(resolve, 150));
        }
      }
      await page.reload();
      await node.click();
      await capture("draft-settings");
      await button(en ? "Generate draft" : "生成样片").click();
      const draft = (await completed(1)).jobs[0];
      assert.ok(draft.externalTaskId && draft.adopted);
      await page.reload();
      await saved();
      await node.locator("video[poster]").waitFor();
      await history.click();
      const finalize = page.locator(".cw-history-entry").getByRole("button", { name: en ? "Generate 1080p final" : "生成 1080p 正片", exact: true });
      await finalize.waitFor();
      await capture("history");
      await finalize.click();
      const result = await completed(2);
      const final = result.jobs.find((job) => job.id !== draft.id);
      assert.ok(
        final.externalTaskId && final.externalTaskId !== draft.externalTaskId,
      );
      assert.equal(final.inputSnapshot.sourceDraftJobId, draft.id);
      assert.equal(final.execution.resolution, "1080P");
      assert.equal(final.adopted, false);
      await page.reload();
      await saved();
      await history.click();
      const candidate = page
        .locator(".cw-history-entry")
        .filter({ hasText: en ? "1080p final · Generated from a draft" : "1080p 正片 · 由历史样片生成" });
      await candidate
        .getByRole("button", {
          name: en ? "Use result" : "选用结果",
          exact: true,
        })
        .click();
      const adopted = await completed(
        2,
        result.results.find((r) => r.jobId === final.id).id,
      );
      for (const [job, height] of [
        [draft, 480],
        [final, 1080],
      ]) {
        const id = job.asset.assetId;
        assert.equal(
          adopted.assets.find((asset) => asset.id === id).metadata.height,
          height,
        );
        const response = await fetch(api + path + `/assets/${id}/content`, {
          headers,
          redirect: "error",
        });
        assert.ok(response.ok);
        const bytes = new Uint8Array(await response.arrayBuffer());
        assert.equal(Buffer.from(bytes.subarray(4, 8)).toString("ascii"), "ftyp");
        const digest = createHash("sha256").update(bytes).digest("hex");
        assert.equal(job.asset.fingerprint, `sha256:${digest}`);
        if (output) console.log(locale, projectId, height, digest);
      }
      await page.reload();
      await saved();
      await node.waitFor();
      await node.locator("video[poster]").waitFor();
      await history.click();
      await page.locator(".cw-history-entry").nth(1).waitFor();
      await page
        .getByText(
          en
            ? "1080p final · Generated from a draft"
            : "1080p 正片 · 由历史样片生成",
          { exact: true },
        )
        .waitFor();
      await capture("final");
      assert.deepEqual(errors, []);
      await page.close();
      if (page.video())
        await page.video().saveAs(join(output, `runninghub-${locale}.webm`));
    }
  } finally {
    await browser.close();
  }
});

test("kling_video", async () => {
  const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
  const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
  const output =
    process.env.CREATION_SCREENSHOTS ?? "/tmp/opendirector-kling-evidence";
  const headers = {
    "X-OpenDirector-Request": "1",
    "Content-Type": "application/json",
  };
  async function call(path, body, method = body ? "POST" : "GET") {
    const response = await fetch(api + path, {
      headers,
      method,
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    assert.ok(response.ok, await response.clone().text());
    return response.status === 204 ? null : response.json();
  }
  async function until(read, accept, label) {
    const deadline = Date.now() + 20000;
    for (;;) {
      const value = await read();
      if (accept(value)) return value;
      assert.ok(Date.now() < deadline, `${label}: ${JSON.stringify(value)}`);
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
  }
  const health = await call("/api/creation-test-health");
  assert.equal(health.isolated, true);
  assert.equal(health.provider, "fixture");
  for (const model of await call("/api/model-configs")) {
    if (
      model.protocol === "kling_video" &&
      model.url === "https://api-beijing.klingai.com"
    )
      await call(`/api/model-configs/${model.id}`, undefined, "DELETE");
  }
  await mkdir(output, { recursive: true });
  const browser = await launchBrowser();
  const copy = {
    "en-US": {
      settings: "Settings",
      models: "Model connections",
      overview: "Video model",
      video: "Video",
      add: "Add service",
      provider: "Provider",
      defaultProvider: "vLLM-Omni video API",
      kling: "Kling official video",
      url: "Service URL (Base URL)",
      save: "Save service",
      close: "Close settings",
      summary: "Text-to-video / first-last frame / image references",
      flashSummary: "Text-to-video / first frame / image references",
      videoNode: "Video",
      saved: "Saved on this device",
      first: "Choose First frame",
      last: "Choose Last frame",
      submit: "Submit generation",
    },
    "zh-CN": {
      settings: "设置",
      models: "模型接入",
      overview: "视频模型",
      video: "视频",
      add: "添加服务",
      provider: "提供商",
      defaultProvider: "vLLM-Omni 视频接口",
      kling: "可灵官方视频",
      url: "服务地址（Base URL）",
      save: "保存服务",
      close: "关闭设置",
      summary: "文生视频 / 首尾帧 / 图片参考",
      flashSummary: "文生视频 / 首帧 / 图片参考",
      videoNode: "视频",
      saved: "已保存到本机",
      first: "选择首帧",
      last: "选择尾帧",
      submit: "提交生成",
    },
  };
  try {
    for (const locale of ["en-US", "zh-CN"]) {
      const text = copy[locale];
      const defaultURL = `https://kling-default-${locale.toLowerCase()}.fixture.invalid/v2`;
      const existing =
        (await call("/api/model-configs")).find(
          (model) => model.url === defaultURL && model.modelId === "MiniMax-H3",
        ) ??
        (await call("/api/model-configs", {
          kind: "video",
          url: defaultURL,
          modelId: "MiniMax-H3",
          apiKey: "fixture",
          protocol: "minimax_video_v2",
          connectionType: "api",
          authMode: "bearer",
        }));
      const projectId = crypto.randomUUID();
      const projectName = `Kling ${locale} ${projectId.slice(0, 8)}`;
      await call(`/api/creation/projects/${projectId}/commands`, {
        commandId: crypto.randomUUID(),
        projectId,
        type: "project.create",
        payload: { name: projectName },
      });
      const snapshot = () => call(`/api/creation/projects/${projectId}`);
      const page = await browser.newPage({
        locale: locale === "en-US" ? "en-US" : "zh-CN",
        viewport: { width: 1600, height: 1100 },
        ...(process.env.KLING_RECORD_VIDEO === "1"
          ? { recordVideo: { dir: output, size: { width: 1280, height: 880 } } }
          : {}),
      });
      page.setDefaultTimeout(20000);
      await page.addInitScript((locale) => {
        localStorage.setItem("opendirector.locale.v1", locale);
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      }, locale);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      page.on("response", async (response) => {
        if (response.status() >= 400 && response.url().endsWith("/commands"))
          console.error(await response.text());
      });
      await page.goto(`${base}/ai-tool/ai-canvas/${projectId}?creation=unified`);
      await page.getByText(text.saved, { exact: true }).waitFor();
      const chatToggle = page.locator(".cw-chat-button");
      if (await chatToggle.getAttribute("aria-expanded") === "true") await chatToggle.click();
      assert.equal(
        await page.locator(".cw-chat-button").getAttribute("aria-expanded"),
        "false",
      );
      await addCanvasNode(page, text.videoNode);
      const initial = await until(
        snapshot,
        (value) => value.generationSpecs.length === 1,
        "default before adding Kling",
      );
      const initialSpec = initial.generationSpecs[0];
      await page.locator(".cw-chat-button[aria-expanded='false']").click();
      const picker = page.locator(".model-picker > .chat-picker-trigger");
      await picker.click();
      await page.getByRole("tab", { name: new RegExp(text.video) }).click();
      await page
        .getByRole("option")
        .filter({ hasText: "MiniMax-H3" })
        .filter({ hasText: new URL(existing.url).host })
        .first()
        .click();
      await page
        .getByRole("button", { name: text.settings, exact: true })
        .click();
      await page.getByRole("button", { name: text.models, exact: true }).click();
      await page
        .locator(".cw-model-setup-row")
        .filter({ hasText: text.overview })
        .getByRole("button")
        .click();
      await page.getByRole("button", { name: text.add, exact: true }).click();
      assert.equal(
        await page
          .getByRole("combobox", { name: text.provider, exact: true })
          .innerText(),
        text.defaultProvider,
      );
      await page
        .getByRole("combobox", { name: text.provider, exact: true })
        .click();
      await page.getByRole("option", { name: text.kling, exact: true }).click();
      assert.equal(
        await page.getByLabel(text.url, { exact: true }).inputValue(),
        "https://api-beijing.klingai.com",
      );
      await page
        .getByLabel("API Key", { exact: true })
        .fill("kling-browser-fixture-only");
      const modelRow = (id) =>
        page.locator(".cw-model-option").filter({
          has: page.getByRole("checkbox", { name: id, exact: true }),
        });
      const standardRow = modelRow("kling-4.0");
      const flashRow = modelRow("kling-4.0-flash");
      for (const [row, id] of [
        [standardRow, "kling-4.0"],
        [flashRow, "kling-4.0-flash"],
        [modelRow("kling-4.5-preview"), "kling-4.5-preview"],
      ]) {
        await row.getByRole("checkbox", { name: id, exact: true }).check();
        await row.locator(".cw-model-row-toggle").click();
      }
      await modelRow("kling-4.5-preview").getByText("480P / 1080P", { exact: true }).waitFor();
      await modelRow("kling-4.5-preview").getByText(/1–9/).waitFor();
      await standardRow.getByText(text.summary, { exact: true }).waitFor();
      await standardRow.getByText("720P / 1080P", { exact: true }).waitFor();
      await flashRow.getByText(text.flashSummary, { exact: true }).waitFor();
      await flashRow.getByText("720P", { exact: true }).waitFor();
      await standardRow
        .getByText("720P / 1080P", { exact: true })
        .scrollIntoViewIfNeeded();
      await page.screenshot({
        path: join(output, `provider-${locale}.png`),
        fullPage: true,
      });
      await page.getByRole("button", { name: text.save, exact: true }).click();
      await page.getByRole("button", { name: text.add, exact: true }).waitFor();
      await page.getByRole("button", { name: text.close, exact: true }).click();
      await page.reload();
      await page.getByText(text.saved, { exact: true }).waitFor();
      await addCanvasNode(page, text.videoNode);
      const defaults = await until(
        snapshot,
        (value) => value.generationSpecs.length === 2,
        "new default node",
      );
      assert.equal(
        defaults.generationSpecs.find((spec) => spec.id !== initialSpec.id)
          .modelConfigId,
        existing.id,
      );
      assert.equal(
        defaults.generationSpecs.find((spec) => spec.id === initialSpec.id)
          .modelConfigId,
        initialSpec.modelConfigId,
      );
      const configs = await call("/api/model-configs");
      const kling = configs.findLast(
        (model) =>
          model.protocol === "kling_video" &&
          model.modelId === "kling-4.0" &&
          model.url === "https://api-beijing.klingai.com",
      );
      assert.ok(kling);
      const preview = configs.find((model) => model.modelId === "kling-4.5-preview" && model.protocol === "kling_video");
      assert.equal(preview.inputRules.maxImages, 9);
      assert.deepEqual(preview.inputRules.videoModes, ["first_frame", "reference"]);
      assert.deepEqual(kling.inputRules.frameRoles, [
        "first_frame",
        "last_frame",
      ]);
      const flash = configs.find((model) => model.modelId === "kling-4.0-flash");
      assert.ok(flash);
      assert.deepEqual(flash.inputRules.frameRoles, ["first_frame"]);
      assert.deepEqual(flash.inputRules.outputResolutions, ["720P"]);
      assert.deepEqual(
        flash.inputRules.videoCapabilities.outputs[0].durations,
        Array.from({ length: 18 }, (_, index) => index + 3),
      );
      const png = await page.evaluate(() => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 400;
        canvas.getContext("2d").fillRect(0, 0, 400, 400);
        return canvas.toDataURL("image/png").split(",")[1];
      });
      for (const name of ["first.png", "last.png"]) {
        await page
          .getByLabel(
            locale === "en-US" ? "Choose local asset files" : "选择本地素材文件",
            { exact: true },
          )
          .setInputFiles({
            name,
            mimeType: "image/png",
            buffer: Buffer.from(png, "base64"),
          });
        await until(
          snapshot,
          (value) =>
            value.canvasItems.filter((item) => item.kind === "image").length ===
            (name === "first.png" ? 1 : 2),
          "image upload",
        );
      }
      const sources = (await snapshot()).canvasItems.filter(
        (item) => item.kind === "image",
      );
      for (const [name, mode, roles] of [
        ["text", "reference", []],
        ["first", "first_frame", ["first_frame"]],
        ["frames", "first_frame", ["first_frame", "last_frame"]],
        ["references", "reference", ["reference", "reference"]],
        ["preview", "reference", ["reference", "reference"]],
      ]) {
        const created = await page.evaluate(
          async ({ projectId, modelId, sources, mode, roles, name }) => {
            const { creationClient } =
              await import("/src/backend/creationClient.ts");
            const client = creationClient(projectId);
            await client.refresh();
            const specId = crypto.randomUUID(),
              itemId = crypto.randomUUID();
            const receipt = await client.command("canvas.createGeneration", {
              spec: {
                id: specId,
                projectId,
                kind: "video",
                purpose: "generation",
                modelConfigId: modelId,
                prompt: "Create a short video",
                parameters: {
                  videoMode: name === "first" ? "reference" : mode,
                  resolution: "1080P",
                  durationSeconds: 5,
                  aspectRatio:
                    name === "first"
                      ? "16:9"
                      : mode === "first_frame"
                        ? null
                        : "16:9",
                },
              },
              item: {
                id: itemId,
                projectId,
                kind: "video",
                position: { x: 400, y: 50 },
                binding: { role: "generation", objectRef: { id: specId } },
              },
              references: (name === "first" ? ["reference"] : roles).map(
                (role, index) => ({
                  id: crypto.randomUUID(),
                  projectId,
                  targetSpecId: specId,
                  binding: "follow_current",
                  source: { id: sources[index].id },
                  role,
                  order: index,
                }),
              ),
            });
            assertReceipt(receipt);
            function assertReceipt(value) {
              if (value.status !== "applied") throw Error(JSON.stringify(value));
            }
            return { specId, itemId };
          },
          { projectId, modelId: name === "preview" ? preview.id : kling.id, sources, mode, roles, name },
        );
        await page.reload();
        await page
          .locator(`.react-flow__node[data-id="${created.itemId}"]`)
          .click();
        let firstSourceId = sources[0].id;
        if (name === "first") {
          await page
            .getByRole("button", {
              name: locale === "en-US" ? "Generation settings" : "生成参数",
              exact: true,
            })
            .click();
          await page
            .getByLabel(locale === "en-US" ? "Video mode" : "视频创作模式", {
              exact: true,
            })
            .selectOption("first-last");
          await page
            .getByRole("button", {
              name: locale === "en-US" ? "Close settings" : "关闭参数",
              exact: true,
            })
            .click();
          const selected = await until(
            snapshot,
            (value) =>
              value.references.some(
                (reference) =>
                  reference.active &&
                  reference.targetSpecId === created.specId &&
                  reference.role === "first_frame",
              ),
            "first frame chosen through UI",
          );
          firstSourceId = selected.references.find(
            (reference) =>
              reference.active &&
              reference.targetSpecId === created.specId &&
              reference.role === "first_frame",
          ).source.id;
          assert.equal(
            (await snapshot()).generationSpecs.find(
              (spec) => spec.id === created.specId,
            ).parameters.aspectRatio ?? "adaptive",
            "adaptive",
          );
          await page
            .locator(`.react-flow__node[data-id="${created.itemId}"]`)
            .click();
        }
        if (mode === "first_frame") {
          assert.equal(
            await page.getByLabel(text.first, { exact: true }).inputValue(),
            firstSourceId,
          );
          assert.equal(
            await page.getByLabel(text.last, { exact: true }).inputValue(),
            roles.length === 2 ? sources[1].id : "",
          );
        }
        if (name === "frames") {
          const swap = page.getByRole("button", {
            name:
              locale === "en-US" ? "Swap first and last frames" : "互换首尾帧",
            exact: true,
          });
          await swap.click();
          await until(
            snapshot,
            (value) =>
              value.references.some(
                (reference) =>
                  reference.active &&
                  reference.targetSpecId === created.specId &&
                  reference.role === "first_frame" &&
                  reference.source.id === sources[1].id,
              ),
            "frame swap saved",
          );
          assert.equal(
            await page.getByLabel(text.first, { exact: true }).inputValue(),
            sources[1].id,
          );
          await swap.click();
          await until(
            snapshot,
            (value) =>
              value.references.some(
                (reference) =>
                  reference.active &&
                  reference.targetSpecId === created.specId &&
                  reference.role === "first_frame" &&
                  reference.source.id === sources[0].id,
              ),
            "frame swap restored",
          );
        }
        await page
          .getByRole("button", {
            name: locale === "en-US" ? "Generate" : text.submit,
            exact: true,
          })
          .click();
        const result = await until(
          snapshot,
          (value) =>
            value.jobs.some(
              (job) =>
                job.inputSnapshot.spec.id === created.specId &&
                job.status === "succeeded",
            ),
          name,
        );
        const job = result.jobs.find(
          (job) => job.inputSnapshot.spec.id === created.specId,
        );
        if (name === "preview") {
          assert.equal(job.inputSnapshot.model.modelId, preview.modelId);
          assert.equal(job.inputSnapshot.references.length, 2);
          await page.reload();
          await page.locator(`.react-flow__node[data-id="${created.itemId}"] video`).first().waitFor();
        }
        assert.ok(job.asset);
        assert.equal(job.adopted, true);
        assert.equal(
          result.generationSpecs.find((spec) => spec.id === created.specId)
            .currentResultId,
          result.results.find((result) => result.jobId === job.id).id,
        );
        await page.screenshot({
          path: join(output, `${name}-${locale}.png`),
          fullPage: true,
        });
      }
      const unopenedId = crypto.randomUUID();
      await call(`/api/creation/projects/${unopenedId}/commands`, {
        commandId: crypto.randomUUID(),
        projectId: unopenedId,
        type: "project.create",
        payload: { name: `Kling unopened ${unopenedId.slice(0, 8)}` },
      });
      const unopened = await browser.newPage({
        locale: locale === "en-US" ? "en-US" : "zh-CN",
        viewport: { width: 1600, height: 1100 },
      });
      await unopened.addInitScript((locale) => {
        localStorage.setItem("opendirector.locale.v1", locale);
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      }, locale);
      const assistantPath = `/api/creation/projects/${unopenedId}/assistant`;
      let releaseAssistant;
      const assistantGate = new Promise((resolve) => {
        releaseAssistant = resolve;
      });
      let assistantHeld = false;
      await unopened.route(`**${assistantPath}`, async (route) => {
        if (route.request().method() === "GET") {
          assistantHeld = true;
          await assistantGate;
        }
        await route.continue();
      });
      const available = configs
        .filter((model) => model.kind === "video")
        .sort(
          (a, b) =>
            a.modelId.localeCompare(b.modelId) || a.id.localeCompare(b.id),
        );
      const expectedDefault = available[0].id;
      const catalog = configs.filter((model) => model.id !== expectedDefault);
      catalog.push(available[0]);
      let firstVideoId;
      await unopened.route("**/api/model-configs", (route) => {
        if (route.request().method() !== "GET") return route.continue();
        firstVideoId = catalog.find((model) => model.kind === "video").id;
        return route.fulfill({ json: catalog });
      });
      try {
        await unopened.goto(
          `${base}/ai-tool/ai-canvas/${unopenedId}?creation=unified`,
        );
        await unopened.getByText(text.saved, { exact: true }).waitFor();
        headers["X-OpenDirector-Client-Partition"] = await unopened.evaluate(() =>
          localStorage.getItem("opendirector.clientPartition.v1") ?? "");
        await until(async () => assistantHeld, Boolean, "assistant read held");
        // Keep the canvas-only path while the assistant's model selection is loading.
        const chatToggle = unopened.locator(".cw-chat-button");
        if (await chatToggle.getAttribute("aria-expanded") === "true") await chatToggle.click();
        assert.equal(
          await unopened.locator(".cw-chat-button").getAttribute("aria-expanded"),
          "false",
        );
        await addCanvasNode(unopened, text.videoNode);
        const defaultAfterAdding = await until(
          () => call(`/api/creation/projects/${unopenedId}`),
          (value) => value.generationSpecs.length === 1,
          "unopened assistant default after adding Kling",
        );
        assert.ok(firstVideoId);
        assert.notEqual(firstVideoId, expectedDefault);
        assert.equal(
          defaultAfterAdding.generationSpecs[0].modelConfigId,
          expectedDefault,
        );
        releaseAssistant();
        // Draft persistence confirms that the actual hook has resolved and saved
        // its picker selection; merely waiting for the response is insufficient.
        await until(
          () => call(assistantPath),
          (value) => Boolean(value.modelSelections?.video),
          "assistant picker persisted",
        );
        await addCanvasNode(unopened, text.videoNode);
        const afterLoading = await until(
          () => call(`/api/creation/projects/${unopenedId}`),
          (value) => value.generationSpecs.length === 2,
          "default after assistant loads",
        );
        assert.ok(
          afterLoading.generationSpecs.every(
            (spec) => spec.modelConfigId === expectedDefault,
          ),
        );
        assert.equal(
          (await call(assistantPath)).modelSelections.video,
          expectedDefault,
        );
        console.log(
          JSON.stringify({
            event: "kling-default-loading",
            locale,
            expectedDefault,
            before: defaultAfterAdding.generationSpecs.map(
              (spec) => spec.modelConfigId,
            ),
            after: afterLoading.generationSpecs.map((spec) => spec.modelConfigId),
          }),
        );
      } finally {
        releaseAssistant();
      }
      await unopened.close();
      assert.deepEqual(errors, []);
      await page.close();
    }
    console.log(
      JSON.stringify({
        passed: true,
        locales: ["en-US", "zh-CN"],
        checks: [
          "optional provider",
          "default preserved",
          "unopened assistant default preserved",
          "native capability facts",
          "text",
          "first frame",
          "first and last frames",
          "image references",
          "real fixture media and adoption",
        ],
      }),
    );
  } finally {
    await browser.close();
  }
});

test("video_capability_roles", async () => {
  /** Actual UI, capability HTTP discovery and saved substitute video; no model inference. */

  const base = process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179";
  const api = process.env.CREATION_API_URL ?? "http://127.0.0.1:8019";
  const headers = {
    "X-OpenDirector-Request": "1",
    "Content-Type": "application/json",
  };
  async function call(path, body, method = body ? "POST" : "GET") {
    const response = await fetch(api + path, {
      method,
      headers,
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    assert.ok(response.ok, await response.clone().text());
    return response.status === 204 ? null : response.json();
  }
  async function until(read, accepts) {
    const deadline = Date.now() + 20000;
    while (Date.now() < deadline) {
      const value = await read();
      if (accepts(value)) return value;
      await new Promise((resolve) => setTimeout(resolve, 80));
    }
    throw Error("Video capability workflow did not reach the expected state");
  }
  assert.equal((await call("/api/creation-test-health")).isolated, true);
  let mode = "denied",
    queries = 0;
  const modelId = "MiniMaxAI/MiniMax-H3";
  function declaration() {
    const route = {
      transport: "http",
      method: "POST",
      path: "/v1/videos",
      exposure: "enabled",
    };
    const imageRoles = {
      reference_image: { support: "supported" },
      ...(mode === "denied" ? { first_frame: { support: "unsupported" } } : {}),
    };
    const editRoles = {
      source_video: { support: "supported" },
      video_noise_mask: { support: "supported" },
      ...(mode === "denied"
        ? { audio_noise_mask: { support: "unsupported" } }
        : {}),
    };
    return {
      object: "omni.capabilities",
      schema_version: 1,
      observed_at: new Date().toISOString(),
      models: [
        {
          id: modelId,
          operations: {
            video_generation: {
              support: "supported",
              exposure: "enabled",
              profiles: [
                {
                  id: "image_to_video",
                  support: "supported",
                  required_inputs: ["text", "image"],
                  outputs: ["video"],
                  routes: [{ ...route, request: { inputs: imageRoles } }],
                },
                {
                  id: "video_to_video",
                  support: "supported",
                  required_inputs: ["text", "video"],
                  outputs: ["video"],
                  routes: [{ ...route, request: { inputs: editRoles } }],
                },
              ],
            },
          },
        },
      ],
      routes: [route],
    };
  }
  const service = createServer((request, response) => {
    assert.equal(request.url, "/v1/omni/capabilities");
    queries += 1;
    response
      .writeHead(200, { "Content-Type": "application/json" })
      .end(JSON.stringify(declaration()));
  });
  service.listen(0, "127.0.0.1");
  await once(service, "listening");
  const browser = await launchBrowser();
  let saved;
  const evidence = [];
  try {
    saved = await call("/api/model-configs", {
      kind: "video",
      url: `http://127.0.0.1:${service.address().port}/v1`,
      modelId,
      apiKey: "",
      protocol: "vllm_omni",
      connectionType: "self_hosted",
      authMode: "none",
    });
    for (const locale of ["en-US", "zh-CN"]) {
      const en = locale === "en-US";
      const page = await browser.newPage({
        locale,
        viewport: { width: 1600, height: 1100 },
      });
      page.setDefaultTimeout(15000);
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      page.on("request", (request) => {
        const session = request.headers()["x-opendirector-session"];
        if (session) headers["X-OpenDirector-Session"] = session;
      });
      await page.addInitScript((locale) => {
        localStorage.setItem("opendirector.locale.v1", locale);
        localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      }, locale);
      const projectId = crypto.randomUUID(),
        projectPath = `/api/creation/projects/${projectId}`;
      delete headers["X-OpenDirector-Session"];
      await call(`${projectPath}/commands`, {
        projectId,
        commandId: crypto.randomUUID(),
        type: "project.create",
        payload: { name: `Video roles ${locale}` },
      });
      await page.goto(`${base}/ai-tool/ai-canvas/${projectId}`);
      await page
        .getByText(en ? "Saved on this device" : "已保存到本机", { exact: true })
        .waitFor();
      const png = await page.evaluate(() => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 256;
        canvas.getContext("2d").fillRect(0, 0, 256, 256);
        return canvas.toDataURL("image/png").split(",")[1];
      });
      await page
        .getByLabel(en ? "Choose local asset files" : "选择本地素材文件", {
          exact: true,
        })
        .setInputFiles({
          name: "first-frame.png",
          mimeType: "image/png",
          buffer: Buffer.from(png, "base64"),
        });
      const uploaded = await until(
        () => call(projectPath),
        (value) => value.canvasItems.length === 1,
      );
      const source = uploaded.canvasItems[0];
      const created = await page.evaluate(
        async ({ projectId, modelConfigId, sourceId }) => {
          const { creationClient } =
            await import("/src/backend/creationClient.ts");
          const client = creationClient(projectId);
          await client.refresh();
          const specId = crypto.randomUUID(),
            itemId = crypto.randomUUID();
          const result = await client.command("canvas.createGeneration", {
            spec: {
              id: specId,
              projectId,
              kind: "video",
              purpose: "generation",
              modelConfigId,
              prompt: "Preserve video draft",
              parameters: { videoMode: "first_frame", durationSeconds: 5 },
            },
            item: {
              id: itemId,
              projectId,
              kind: "video",
              position: { x: 500, y: 150 },
              binding: { role: "generation", objectRef: { id: specId } },
            },
            references: [
              {
                id: crypto.randomUUID(),
                projectId,
                targetSpecId: specId,
                binding: "follow_current",
                source: { id: sourceId },
                role: "first_frame",
                order: 0,
              },
            ],
          });
          if (result.status !== "applied") throw Error(JSON.stringify(result));
          return { specId, itemId };
        },
        { projectId, modelConfigId: saved.id, sourceId: source.id },
      );
      mode = "denied";
      await call("/api/model-configs/availability", {
        configIds: [saved.id],
        manual: true,
      });
      const blocked = (await call("/api/tools")).tools;
      for (const id of ["dynamic-poster", "video-edit"]) {
        const tool = blocked.find((tool) => tool.id === id);
        const capability =
          id === "dynamic-poster" ? "video.first_frame" : "video.edit";
        assert.equal(
          tool.models[capability].find((model) => model.id === saved.id)
            .availability.status,
          "unavailable",
        );
      }
      await page.reload();
      await page
        .getByRole("button", { name: en ? "Settings" : "设置", exact: true })
        .click();
      await page
        .getByRole("button", {
          name: en ? "Model connections" : "模型接入",
          exact: true,
        })
        .click();
      await page
        .locator(".cw-model-setup-row")
        .filter({ hasText: en ? "Video model" : "视频模型" })
        .getByRole("button")
        .click();
      const card = page.locator(".cw-model-service").filter({ hasText: modelId });
      await card.locator("summary").first().click();
      await card
        .getByRole("button", {
          name: /^(Check|Refresh|Retry|检查|刷新|重试)$/,
          exact: true,
        })
        .click();
      await card
        .getByText(en ? "Input requirements" : "输入要求", { exact: true })
        .click();
      await card
        .getByText(en ? "First-frame image" : "首帧图片", { exact: true })
        .waitFor();
      await card
        .getByText(en ? "Audio editing mask" : "音频编辑蒙版", { exact: true })
        .waitFor();
      await until(
        () =>
          card
            .getByRole("button", {
              name: /^(Check|Refresh|Retry|检查|刷新|重试)$/,
              exact: true,
            })
            .isEnabled(),
        Boolean,
      );
      if (en) assert.doesNotMatch(await card.innerText(), /[\u3400-\u9fff]/);
      if (process.env.CREATION_SCREENSHOTS) {
        await mkdir(process.env.CREATION_SCREENSHOTS, { recursive: true });
        await page.screenshot({
          path: join(
            process.env.CREATION_SCREENSHOTS,
            `video-roles-${locale}.png`,
          ),
          fullPage: true,
        });
      }
      await page
        .getByRole("button", {
          name: en ? "Close settings" : "关闭设置",
          exact: true,
        })
        .click();
      await page
        .locator(`.react-flow__node[data-id="${created.itemId}"]`)
        .click();
      const composer = page.locator(".cw-generation-composer");
      assert.match(await composer.innerText(), /Preserve video draft/);
      const before = await call(projectPath);
      const callsBefore = (await call("/api/creation-test-health")).calls.length;
      const receiptPromise = page.waitForResponse(
        (response) =>
          response.url().endsWith("/commands") &&
          response.request().postDataJSON()?.type === "generation.submit",
      );
      await composer.locator("button.cw-run-button").click();
      const receipt = await (await receiptPromise).json();
      assert.equal(receipt.status, "rejected");
      assert.equal((await call(projectPath)).jobs.length, 0);
      assert.equal(
        (await call("/api/creation-test-health")).calls.length,
        callsBefore,
      );
      assert.deepEqual((await call(projectPath)).references, before.references);
      assert.match(await composer.innerText(), /Preserve video draft/);
      mode = "unknown";
      await call("/api/model-configs/availability", {
        configIds: [saved.id],
        manual: true,
      });
      const unknown = (await call("/api/tools")).tools.find(
        (tool) => tool.id === "dynamic-poster",
      );
      assert.equal(
        unknown.models["video.first_frame"].find((model) => model.id === saved.id)
          .availability.status,
        "unknown",
      );
      assert.equal(unknown.available, true);
      await page.reload();
      await page
        .locator(`.react-flow__node[data-id="${created.itemId}"]`)
        .click();
      assert.match(await composer.innerText(), /Preserve video draft/);
      let submitReceipt;
      let finished;
      try {
        const [response] = await Promise.all([
          page.waitForResponse(
            (response) =>
              response.url().endsWith(`${projectPath}/commands`) &&
              response.request().postDataJSON()?.type === "generation.submit",
          ),
          composer.locator("button.cw-run-button").click(),
        ]);
        submitReceipt = await response.json();
        assert.equal(
          submitReceipt.status,
          "accepted",
          JSON.stringify(submitReceipt),
        );
        finished = await until(
          () => call(projectPath),
          (value) => value.jobs[0]?.status === "succeeded",
        );
      } catch (error) {
        const diagnostics = await Promise.allSettled([
          call(projectPath),
          call("/api/creation-test-health"),
          composer.innerText(),
        ]);
        console.error(
          "Video capability generation diagnostics",
          JSON.stringify({
            locale,
            projectId,
            specId: created.specId,
            submitReceipt,
            pageErrors: errors,
            diagnostics: diagnostics.map((result, index) => ({
              source: ["project", "fixtureHealth", "composer"][index],
              ...(result.status === "fulfilled"
                ? {
                    value:
                      index === 0 ? { jobs: result.value.jobs } : result.value,
                  }
                : { error: String(result.reason) }),
            })),
          }),
        );
        throw error;
      }
      assert.equal(finished.jobs[0].inputSnapshot.model.modelId, modelId);
      assert.equal(
        finished.jobs[0].inputSnapshot.spec.prompt,
        "Preserve video draft",
      );
      assert.equal(finished.jobs[0].inputSnapshot.references.length, 1);
      assert.equal(finished.jobs[0].technicalCheck.status, "passed");
      const output = finished.assets.find((asset) => asset.kind === "video");
      const media = await fetch(
        `${api}${projectPath}/assets/${output.id}/content`,
        { headers },
      );
      assert.equal(media.status, 200);
      assert.ok((await media.arrayBuffer()).byteLength > 0);
      assert.deepEqual(errors, []);
      evidence.push({
        locale,
        jobs: finished.jobs.length,
        output: output.metadata,
        preservedReferences: true,
      });
      await page.close();
    }
    console.log(JSON.stringify({ passed: true, queries, evidence }));
  } finally {
    if (saved) await call(`/api/model-configs/${saved.id}`, undefined, "DELETE");
    await browser.close();
    service.closeAllConnections();
    await new Promise((resolve) => service.close(resolve));
  }
});
