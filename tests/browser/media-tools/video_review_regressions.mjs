/** Real adapters, loopback HTTP and bilingual UI. Start creation_server.py with
 * --http-generation-fixture. Only the model response bytes are substituted. */
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { once } from "node:events";
import { spawnSync } from "node:child_process";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { launchBrowser } from "../engine.mjs";
import { fastH3CapabilityFlow } from "../fasth3_capability_flow.mjs";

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
async function until(read, accepts, label) {
  const deadline = Date.now() + 20000;
  let value;
  while (Date.now() < deadline) {
    value = await read();
    if (accepts(value)) return value;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw Error(`${label}: ${JSON.stringify(value)}`);
}
assert.equal(
  (await call("/api/creation-test-health")).httpGenerationFixture,
  true,
);
const media = spawnSync("ffmpeg", [
  "-v",
  "error",
  "-f",
  "lavfi",
  "-i",
  "color=c=blue:s=64x48:r=24",
  "-t",
  "1",
  "-c:v",
  "libx264",
  "-threads",
  "1",
  "-pix_fmt",
  "yuv420p",
  "-movflags",
  "frag_keyframe+empty_moov",
  "-f",
  "mp4",
  "pipe:1",
]);
assert.equal(media.status, 0, media.stderr.toString());
const modelId = "MiniMaxAI/MiniMax-H3",
  posts = [];
let mode = "open",
  pauseTime,
  fastLimit = 10;
let videoFault;
const contentRequests = [];
function declaration() {
  const route = {
    transport: "http",
    method: "POST",
    path: "/v1/videos",
    exposure: mode === "closed" ? "disabled" : "enabled",
  };
  const profile = (id, support, inputs = {}, parameters = {}) => ({
    id,
    support,
    required_inputs: ["text"],
    outputs: ["video"],
    routes: [{ ...route, request: { inputs, parameters } }],
  });
  return {
    object: "omni.capabilities",
    schema_version: 1,
    observed_at: new Date().toISOString(),
    routes: [route],
    models: [
      {
        id: modelId,
        operations: {
          video_generation: {
            support: "supported",
            exposure: "enabled",
            ...(mode === "paused"
              ? {
                  execution: {
                    state: "paused",
                    scope: "deployment",
                    observed_at: pauseTime,
                  },
                }
              : {}),
            profiles: [
              profile("text_to_video", "supported"),
              profile("video_to_video", "unsupported"),
              profile("video_continuation", "supported", {
                video: { support: "supported", min_count: 0, max_count: 0 },
              }),
              profile(
                "image_to_video",
                "supported",
                {
                  image: { support: "supported", min_count: 1, max_count: 1 },
                  first_frame: mode === "poster_minimum"
                    ? { support: "supported", min_count: 2 }
                    : { support: "supported", max_count: 1 },
                },
                {
                  num_frames: {
                    type: "integer",
                    maximum: mode === "poster10" ? 10 : 124,
                  },
                },
              ),
            ],
          },
        },
      },
      {
        id: "FastH3-Omni-INT8",
        operations: { video_generation: { support: "supported", exposure: "enabled", profiles: [
          profile("image_to_video", "supported", {
            image: { support: "supported", min_count: 2, max_count: 2 },
            first_frame: { support: "supported", min_count: 1, max_count: 1 },
            last_frame: { support: "supported", min_count: 1, max_count: 1 },
          }, { num_inference_steps: { type: "integer", maximum: fastLimit } }),
        ] } },
      },
    ],
  };
}
const service = createServer(async (request, response) => {
  try {
    let result;
    if (request.url === "/v1/omni/capabilities") result = declaration();
    else if (request.method === "POST" && request.url === "/v1/videos") {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      const form = await new Request("http://fixture/v1/videos", {
        method: "POST",
        headers: request.headers,
        body: Buffer.concat(chunks),
      }).formData();
      const fields = {},
        files = [];
      for (const [key, value] of form) {
        if (typeof value === "string") fields[key] = value;
        else files.push({ key, name: value.name, size: value.size });
      }
      posts.push({ fields, files });
      result = videoFault === "unknown"
        ? { status: "queued" }
        : { id: `video_gen_${posts.length}`, status: "queued" };
    } else if (/^\/v1\/videos\/video_gen_\d+\/content$/.test(request.url)) {
      contentRequests.push(request.url);
      if (videoFault === "download") {
        response.writeHead(503).end();
        return;
      }
      response
        .writeHead(200, { "Content-Type": "video/mp4" })
        .end(media.stdout);
      return;
    } else if (/^\/v1\/videos\/video_gen_\d+$/.test(request.url)) {
      const id = request.url.split("/").at(-1);
      if (videoFault === "waiting") {
        response.writeHead(504).end();
        return;
      }
      result = videoFault === "failed"
        ? { id, status: "failed", error: { code: "insufficient_quota" } }
        : { id, status: "completed" };
    } else
      throw Error(`Unexpected model request: ${request.method} ${request.url}`);
    response
      .writeHead(200, { "Content-Type": "application/json" })
      .end(JSON.stringify(result));
  } catch (error) {
    response.writeHead(500).end(String(error));
  }
});
service.listen(0, "127.0.0.1");
await once(service, "listening");
async function videoFailureFlow({ page, path, first, select, locale }) {
  const en = locale === "en-US";
  const composer = page.locator(".cw-generation-composer");
  await select(first.itemId);
  const node = page.locator(`.react-flow__node[data-id="${first.itemId}"]`);
  const notice = node.locator(".cw-generation-issue");
  const currentResult = (s) =>
    s.generationSpecs.find((spec) => spec.id === first.specId).currentResultId;
  const oldResult = currentResult(await call(path));
  assert.ok(oldResult);
  const issue = async (kind, detail) => {
    await node.locator(`.cw-generation-issue[data-issue-kind="${kind}"]`).waitFor();
    assert.match(await notice.innerText(), detail);
    assert.equal(await page.locator(".cw-generation-issue").count(), 1);
    assert.equal(currentResult(await call(path)), oldResult);
  };
  for (const kind of ["failed", "unknown", "waiting"]) {
    videoFault = kind;
    const before = posts.length;
    await composer.locator("button.cw-run-button").click();
    await issue(kind, {
      failed: en ? /quota.*check the plan/is : /额度不足.*核对套餐/s,
      unknown: en ? /do not submit it again/i : /确认前请勿重复提交/,
      waiting: en ? /timed out.*may still be working/is : /任务查询超时.*可能仍在生成/s,
    }[kind]);
    if (process.env.CREATION_SCREENSHOTS) await node.screenshot({
      path: join(process.env.CREATION_SCREENSHOTS, `${kind}-${locale}.png`),
    });
    assert.equal(posts.length, before + 1);
    const latest = (await call(path)).jobs.at(-1);
    assert.equal(latest.originItemId, first.itemId);
    if (kind === "failed") {
      assert.equal(latest.errorDetails.providerStatus, "failed");
      assert.equal(await notice.getByRole("button").count(), 0);
      await page.getByRole("button", { name: en ? "中文" : "EN", exact: true }).click();
      await notice.getByText(en ? "视频生成失败" : "Video generation failed").waitFor();
      await page.getByRole("button", { name: en ? "EN" : "中文", exact: true }).click();
      await notice.getByText(en ? "Video generation failed" : "视频生成失败").waitFor();
      await page.reload();
      await issue("failed", en ? /quota/i : /额度不足/);
      await select(first.itemId);
    } else if (kind === "unknown") {
      assert.equal(latest.errorDetails.category, "submission_unknown");
      assert.equal(latest.recovery, "review");
      assert.equal(await notice.getByRole("button").count(), 0);
    } else {
      assert.equal(latest.errorDetails.httpStatus, 504);
      assert.equal(latest.errorDetails.stage, "poll");
      assert.equal(latest.recovery, "remote");
    }
  }
  const interrupted = await call(path);
  const originalJob = interrupted.jobs.at(-1);
  const submitted = posts.length;
  const downloads = contentRequests.length;
  const recoveries = [];
  const recordRecovery = (request) => {
    if (request.method() !== "POST" || !request.url().endsWith("/commands")) return;
    const command = request.postDataJSON();
    if (command.type === "job.recover") recoveries.push(command.payload.jobId);
  };
  const closeHistory = page.getByRole("button", { name: en ? "Close sidebar" : "关闭侧栏", exact: true });
  const checkHistory = async (stage, detail) => {
    await page.getByRole("button", { name: en ? "Generation history" : "生成历史", exact: true }).click();
    const row = page.locator(".cw-history-entry").first();
    const text = await row.innerText();
    const title = await notice.locator("strong").innerText();
    assert.equal(text.split(title).length, 2, text);
    assert.match(text, detail);
    if (process.env.CREATION_SCREENSHOTS) await page.screenshot({
      path: join(process.env.CREATION_SCREENSHOTS, `history-${stage}-${locale}.png`),
    });
    return row;
  };
  page.on("request", recordRecovery);
  videoFault = "download";
  const waiting = await checkHistory("waiting", en ? /may still be working.*before submitting again/i : /可能仍在生成.*请勿重复提交/);
  if (en) await waiting.getByRole("button", { name: "Check the original task again" }).click();
  await closeHistory.click();
  if (!en) await notice.getByRole("button", { name: "查询原任务" }).click();
  const generated = en ? /video was generated/i : /视频已生成/;
  await issue("download", generated);
  const downloadJob = (await call(path)).jobs.at(-1);
  assert.equal(downloadJob.errorDetails.stage, "download");
  assert.equal(downloadJob.id, originalJob.id);
  assert.equal(downloadJob.externalTaskId, originalJob.externalTaskId);
  await page.reload();
  await issue("download", generated);
  assert.deepEqual((await call(path)).jobs.at(-1), downloadJob);
  if (process.env.CREATION_SCREENSHOTS) await page.screenshot({
    path: join(process.env.CREATION_SCREENSHOTS, `download-${locale}.png`),
  });
  const download = await checkHistory("download", en ? /original task.*avoid duplicate charges/i : /从原任务下载.*避免重复付费/);
  if (en) await closeHistory.click();
  videoFault = undefined;
  const pending = Promise.withResolvers();
  const holdRecovery = async (route) => {
    if (route.request().postDataJSON()?.type === "job.recover") {
      await pending.promise;
    }
    await route.continue();
  };
  await page.route("**/commands", holdRecovery);
  try {
    const resume = (en ? notice : download).getByRole("button", { name: en ? "Resume download" : "恢复下载" });
    await resume.click();
    const button = en ? notice.getByRole("button") : resume;
    await until(() => button.isDisabled(), Boolean, "pending recovery");
    await button.evaluate((element) => element.click());
  } finally {
    pending.resolve();
  }
  const resumed = await until(() => call(path),
    (s) => s.jobs.some((j) => j.id === originalJob.id && j.status === "succeeded"),
    "same-job video download");
  await page.unroute("**/commands", holdRecovery);
  if (!en) await closeHistory.click();
  await notice.waitFor({ state: "detached" });
  assert.equal(resumed.jobs.length, interrupted.jobs.length);
  assert.equal(resumed.jobs.at(-1).externalTaskId, originalJob.externalTaskId);
  assert.equal(resumed.jobs.at(-1).technicalCheck.status, "passed");
  assert.equal(resumed.results.length, interrupted.results.length + 1);
  assert.equal(resumed.results.find((r) => r.jobId === originalJob.id).id, currentResult(resumed));
  page.off("request", recordRecovery);
  assert.deepEqual(recoveries, [originalJob.id, originalJob.id]);
  assert.equal(posts.length, submitted);
  assert.deepEqual(contentRequests.slice(downloads), Array(2).fill(
    `/v1/videos/${originalJob.externalTaskId}/content`));
  await page.reload();
  const preview = node.locator("video.cw-video-preview");
  await preview.hover();
  await until(() => preview.evaluate(v => v.readyState >= 2 && v.videoWidth === 64 && v.videoHeight === 48),
    Boolean, "reopened video frame");
  assert.equal(await notice.count(), 0);
  if (process.env.CREATION_SCREENSHOTS) await page.screenshot({
    animations: "disabled",
    path: join(process.env.CREATION_SCREENSHOTS, `recovered-${locale}.png`),
  });
  return originalJob.externalTaskId;
}

const browser = await launchBrowser();
let config, page;
const evidence = [];
try {
  config = await call("/api/model-configs", {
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
    mode = "open";
    page = await browser.newPage({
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
    delete headers["X-OpenDirector-Session"];
    const projectId = crypto.randomUUID(),
      path = `/api/creation/projects/${projectId}`;
    await call(path + "/commands", {
      projectId,
      commandId: crypto.randomUUID(),
      type: "project.create",
      payload: { name: `Video review ${locale} ${projectId.slice(0, 8)}` },
    });
    await page.goto(`${base}/ai-tool/ai-canvas/${projectId}`);
    await page
      .getByText(en ? "Saved on this device" : "已保存到本机", { exact: true })
      .waitFor();
    const createNode = async (sourceId) =>
      page.evaluate(
        async ({ projectId, configId, sourceId }) => {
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
              modelConfigId: configId,
              prompt: sourceId
                ? "Continue the lighthouse scene"
                : "A lighthouse at sunset",
              parameters: {
                videoMode: sourceId ? "continuation" : "first_frame",
                durationSeconds: 5,
              },
            },
            item: {
              id: itemId,
              projectId,
              kind: "video",
              position: { x: sourceId ? 500 : 0, y: 100 },
              binding: { role: "generation", objectRef: { id: specId } },
            },
            references: sourceId
              ? [
                  {
                    id: crypto.randomUUID(),
                    projectId,
                    targetSpecId: specId,
                    binding: "follow_current",
                    source: { id: sourceId },
                    role: "continuation",
                    order: 0,
                  },
                ]
              : [],
          });
          if (result.status !== "applied") throw Error(JSON.stringify(result));
          return { specId, itemId };
        },
        { projectId, configId: config.id, sourceId },
      );
    const composer = page.locator(".cw-generation-composer");
    const select = async (itemId) => {
      await page.locator(".cw-workspace").focus();
      await page.keyboard.press("Shift+1");
      await page.locator(`.react-flow__node[data-id="${itemId}"]`).click();
      await composer.waitFor();
    };
    const refresh = async () =>
      call("/api/model-configs/availability", {
        configIds: [config.id],
        manual: true,
      });
    const first = await createNode();
    await refresh();
    await select(first.itemId);
    await composer.locator("button.cw-run-button").click();
    const firstSnapshot = await until(
      () => call(path),
      (s) => s.jobs.some((j) => j.status === "succeeded"),
      "first video",
    );
    const remoteId = firstSnapshot.jobs[0].externalTaskId;
    assert.ok(remoteId?.startsWith("video_gen_"));
    const continuation = await createNode(first.itemId);
    await select(continuation.itemId);
    const original = await call(path),
      count = posts.length;
    for (const blocked of ["closed", "paused"]) {
      mode = blocked;
      pauseTime = new Date().toISOString();
      await refresh();
      await page.reload();
      await select(continuation.itemId);
      assert.match(await composer.innerText(), /Continue the lighthouse scene/);
      const button = composer.locator("button.cw-run-button");
      assert.equal(await button.isDisabled(), true, await composer.innerText());
      assert.equal(posts.length, count);
      const after = await call(path);
      assert.deepEqual(after.jobs, original.jobs);
      assert.deepEqual(after.references, original.references);
      assert.deepEqual(after.generationSpecs, original.generationSpecs);
    }
    // Keep this page mounted. The pause expires independently of the declaration.
    await until(
      () => composer.locator("button.cw-run-button").isEnabled(),
      Boolean,
      "expired pause in composer",
    );
    await composer.locator("button.cw-run-button").click();
    const completed = await until(
      () => call(path),
      (s) =>
        s.jobs.length === 2 && s.jobs.every((j) => j.status === "succeeded"),
      "continuation",
    );
    assert.equal(posts.length, count + 1);
    assert.equal(
      JSON.parse(posts.at(-1).fields.extra_params).continue_from,
      remoteId,
    );
    assert.deepEqual(posts.at(-1).files, []);
    const job = completed.jobs.find(
      (j) => j.inputSnapshot.spec.id === continuation.specId,
    );
    assert.equal(job.inputSnapshot.references[0].transmission, "latent");
    assert.equal(
      job.inputSnapshot.spec.prompt,
      "Continue the lighthouse scene",
    );
    assert.equal(job.technicalCheck.status, "passed");
    // Reopen the project; saved selection, source relationship and output survive.
    await page.reload();
    await select(continuation.itemId);
    assert.match(await composer.innerText(), /Continue the lighthouse scene/);
    mode = "open";
    await refresh();
    const recoveredVideo = await videoFailureFlow({ page, path, first, select, locale });
    await select(continuation.itemId);
    mode = "poster10";
    await refresh();
    await page
      .getByLabel(en ? "Choose local asset files" : "选择本地素材文件", {
        exact: true,
      })
      .setInputFiles({
        name: "poster.png",
        mimeType: "image/png",
        buffer: Buffer.from(
          // 320×256: H3 profiles refuse reference images with an edge under 256 px.
          "iVBORw0KGgoAAAANSUhEUgAAAUAAAAEACAIAAABNqjiRAAACLklEQVR42u3TAQ0AMAjAsHM1SEQsYtABaSUsWXTlA3b6EoCBAQMDBgYDAwYGDAwYGAwMGBgwMBgYMDBgYMDAYGDAwICBAQODgQEDAwYGAwMGBgwMGBgMDBgYMDBgYDAwYGDAwGBgwMCAgQEDg4EBAwMGBgMDBgYMDBgYDAwYGDAwYGAwMGBgwMBgYMDAgIEBA4OBAQMDBgYMDAYGDAwYGAwMGBgwMGBgMDBgYMDAgIHBwICBAQODgQEDAwYGDAwGBgwMGBgMDBgYMDBgYDAwYGDAwICBwcCAgQEDg4EBAwMGBgwMBgYMDBgYMDAYGDAwYGAwMGBgwMCAgcHAgIEBAwMGBgMDBgYMDAYGDAwYGDAwGBgwMGBgMDBgYMDAgIHBwICBAQMDBgYDAwYGDAwGBgwMGBgwMBgYMDBgYMDAYGDAwICBwcCAgQEDAwYGAwMGBgwMBgYMDBgYMDAYGDAwYGDAwGBgwMCAgcHAgIEBAwMGBgMDBgYMDBgYDAwYGDAwGBgwMGBgwMBgYMDAgIEBA4OBAQMDBgYDAwYGDAwYGAwMGBgwMBgYMDBgYMDAYGDAwICBAQODgQEDAwYGAwMGBgwMGBgMDBgYMDBgYDAwYGDAwGBgwMCAgQEDg4EBAwMGBgwMBgYMDBgYDAwYGDAwYGAwMGBgwMBgYMDAgIEBA4OBAQMDBgYMDAYGDAwYGAwMGBgwMGBgMDBgYMDAgIHBwICBAQODgQEDAwYGDAwXDcbVA3zdjIarAAAAAElFTkSuQmCC",
          "base64",
        ),
      });
    const uploaded = await until(
      () => call(path),
      (s) =>
        s.assets.some((a) => a.kind === "image") &&
        s.canvasItems.some((i) => i.kind === "image"),
      "poster source",
    );
    const source = uploaded.canvasItems.find((i) => i.kind === "image");
    const sourceAsset = uploaded.assets.find((a) => a.kind === "image");
    await page
      .getByText(en ? "Saved on this device" : "已保存到本机", { exact: true })
      .waitFor();
    await page.reload();
    const openPoster = async () => {
      await page.locator(`.react-flow__node[data-id="${source.id}"]`).click();
      await page
        .getByRole("button", {
          name: en ? "Tools" : "工具",
          exact: true,
        })
        .click();
      await page
        .getByRole("menuitem", {
          name: en ? "Motion poster" : "动态海报",
          exact: true,
        })
        .click();
    };
    await openPoster();
    const panel = page.locator(".cw-node-task-panel");
    await panel.locator("textarea").fill("Animate the light");
    const submit = panel.locator("button.cw-node-task-primary");
    const taskCount = (await call(path + "/tool-tasks")).tasks.length,
      posterPosts = posts.length;
    const denial = page.waitForResponse(
      (r) => r.url().endsWith("/tool-tasks") && r.request().method() === "POST",
    );
    await submit.click();
    const denied = await denial;
    assert.equal(denied.status(), 409);
    assert.match((await denied.json()).detail, en ? /Frame count/ : /帧数/);
    assert.equal((await call(path + "/tool-tasks")).tasks.length, taskCount);
    assert.equal(posts.length, posterPosts);
    // Submission closes the editor. Reopening must restore the saved draft.
    await openPoster();
    assert.equal(
      await panel.locator("textarea").inputValue(),
      "Animate the light",
    );
    mode = "poster_minimum";
    await refresh();
    await page.reload();
    await openPoster();
    const minimumMessage = en
      ? "Not enough inputs (a first-frame image): at least 2 required; this request provides 1."
      : "首帧图片输入数量不足：至少需要 2，当前请求提供 1。";
    await panel.locator(".cw-node-task-note").filter({ hasText: minimumMessage }).waitFor();
    assert.ok((await panel.locator(".cw-node-task-note").innerText()).includes(minimumMessage + " "));
    assert.equal(await submit.isDisabled(), true);
    assert.equal(await panel.locator("textarea").inputValue(), "Animate the light");
    assert.equal((await call(path + "/tool-tasks")).tasks.length, taskCount);
    assert.equal(posts.length, posterPosts);
    assert.deepEqual((await call(path)).assets.find((a) => a.id === sourceAsset.id), sourceAsset);
    if (process.env.CREATION_SCREENSHOTS) {
      await page.screenshot({
        path: join(process.env.CREATION_SCREENSHOTS, `minimum-${locale}.png`),
        fullPage: true,
      });
    }
    mode = "open";
    await refresh();
    await page.reload();
    await openPoster();
    assert.equal(await panel.locator("textarea").inputValue(), "Animate the light");
    await submit.click();
    const tasks = await until(
      () => call(path + "/tool-tasks"),
      (s) => s.tasks.some((t) => t.status === "succeeded"),
      "dynamic poster",
    );
    const task = tasks.tasks.find((t) => t.status === "succeeded");
    assert.equal(task.videoExecution.requests[0].num_frames, 124);
    assert.equal(task.videoExecution.requests[0].fps, 24);
    assert.equal(posts.at(-1).fields.num_frames, "124");
    assert.equal(posts.at(-1).fields.fps, "24");
    assert.deepEqual(
      posts.at(-1).files.map((f) => f.key),
      ["input_reference"],
    );
    assert.ok(task.outputs[0].durationMs > 0);
    assert.equal(task.modelConfigIds["video.first_frame"], config.id);
    await page
      .locator(`.react-flow__node[data-id="${task.canvas.targetNodeId}"]`)
      .waitFor();
    await page.locator(".cw-workspace").focus();
    await page.keyboard.press("Shift+1");
    await page.locator(`.react-flow__node[data-id="${task.canvas.targetNodeId}"] video.cw-video-preview`).hover();
    await page.waitForFunction((id) => {
      const video = document.querySelector(
        `.react-flow__node[data-id="${id}"] video.cw-video-preview`,
      );
      return (
        video?.videoWidth === 64 &&
        video.videoHeight === 48 &&
        video.duration > 0
      );
    }, task.canvas.targetNodeId);
    assert.deepEqual(errors, []);
    if (process.env.CREATION_SCREENSHOTS) {
      await mkdir(process.env.CREATION_SCREENSHOTS, { recursive: true });
      await page.screenshot({
        path: join(process.env.CREATION_SCREENSHOTS, `review-${locale}.png`),
        fullPage: true,
      });
    }
    const fastH3 = await fastH3CapabilityFlow({ page, call, until, projectId, sourceAsset,
      url: `http://127.0.0.1:${service.address().port}/v1`, posts, setLimit: (value) => { fastLimit = value; }, locale });
    assert.deepEqual(errors, []);
    evidence.push({
      locale,
      fastH3,
      continuationRemoteId: remoteId,
      recoveredVideo,
      continuationUploads: 0,
      posterFrames: 124,
      posterFps: 24,
      minimumCountMessage: minimumMessage,
      minimumCountTasks: 0,
      minimumCountGenerationRequests: 0,
      jobs: completed.jobs.length,
      toolTasks: tasks.tasks.length,
    });
    await page.close();
  }
  console.log(JSON.stringify({ passed: true, evidence, posts }));
} catch (error) {
  if (page && process.env.CREATION_SCREENSHOTS) {
    await writeFile(
      join(process.env.CREATION_SCREENSHOTS, "review-failure.txt"),
      await page.locator("body").innerText(),
    );
    await page.screenshot({
      path: join(process.env.CREATION_SCREENSHOTS, "review-failure.png"),
      fullPage: true,
    });
  }
  throw error;
} finally {
  if (config)
    await call(`/api/model-configs/${config.id}`, undefined, "DELETE");
  await browser.close();
  service.closeAllConnections();
  await new Promise((resolve) => service.close(resolve));
}
