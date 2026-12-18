/** Exercise the production editor with controlled Host responses and a renderer spy. */
import assert from "node:assert/strict";
import { launchBrowser } from "../engine.mjs";

const browser = await launchBrowser();
try {
  for (const locale of ["en-US", "zh-CN"]) {
    const page = await browser.newPage({
      locale,
      viewport: { width: 1500, height: 950 },
    });
    page.setDefaultTimeout(6000);
    const errors = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await page.addInitScript((lang) => {
      localStorage.setItem("opendirector.modelSetup.v1", "dismissed");
      localStorage.setItem("opendirector.locale.v1", lang);
    }, locale);
    await page.route("**/src/main.tsx*", async (route) => {
      // Use the dev server's React instance, without opening a real project.
      const response = await route.fetch();
      const imports = (await response.text()).split("import App from")[0];
      await route.fulfill({
        response,
        body:
          imports +
          "\nwindow.mount = (Component, props) => React.createElement(Component, props); window.root = ReactDOM.createRoot(document.getElementById('root'));",
      });
    });
    await page.route("**/timelineRender.ts*", (route) =>
      route.fulfill({
        contentType: "application/javascript",
        body: "export async function renderTimelineMp4(t) {window.events.push(['render',t]);return new Blob(['mp4']);}",
      }),
    );
    await page.goto(process.env.CREATION_WEB_URL ?? "http://127.0.0.1:5179");
    await page.evaluate(async () => {
      await import("/src/features/canvas/workspace.css");
      const { TimelineEditor } =
        await import("/src/features/timeline/TimelineEditor.tsx");
      const { I18nProvider } = await import("/src/i18n/I18nProvider.tsx");
      const { creationClient } = await import("/src/backend/creationClient.ts");
      const { createNode } = await import("/src/features/providers/model.ts");
      const { tNow } = await import("/src/i18n/messages.ts");
      window.label = tNow;
      const pid = crypto.randomUUID();
      window.events = [];
      window.requests = [];
      const a = {
        id: "a",
        kind: "video",
        title: "A.mp4",
        durationSeconds: 4,
        assetId: "a",
        src: "data:video/mp4;base64,YQ==",
      };
      const c = {
        id: "c",
        kind: "video",
        title: "C.mp4",
        durationSeconds: 4,
        stagedImportId: "staged",
        src: "opendirector-import://" + pid + "/staged",
      };
      const node = createNode("timeline");
      const timeline = node.data.timeline;
      timeline.tracks[0].clips = [
        {
          id: "clip",
          resource: a,
          inPoint: 0,
          outPoint: 2,
          speed: 1,
          volume: 1,
          muted: false,
        },
      ];
      timeline.importedAssets = [c];
      const client = creationClient(pid);
      client.snapshot = { assets: [{ id: "a", storage: { kind: "linked" } }] };
      client.getLinkedMediaStatus = async () => ({ assets: [], imports: [] });
      client.checkLinkedReadiness = (ids, imports) =>
        new Promise((resolve, reject) =>
          requests.push({ ids, imports, resolve, reject }),
        );
      window.respond = (index, state) => {
        const request = requests[index];
        if (state === "error") request.reject(new Error("Host unavailable"));
        else
          request.resolve({
            overall: state,
            ready: state === "ready",
            assets: [],
            imports: [],
          });
      };
      const props = {
        node,
        projectId: pid,
        latestNode: node,
        onClose: () => events.push(["close"]),
        onApply: async (t) => {
          events.push(["apply", t]);
          return !window.rejectSave;
        },
        onRender: async () => true,
        onExportEditablePackage: async (t) => {
          events.push(["package", t]);
          if (window.rejectSave) throw Error("save refused");
          return new Blob(["zip"]);
        },
        onRefreshFromProject: () => events.push(["refresh"]),
      };
      let key = 0;
      window.show = (patch = {}, reset = false) => {
        if (reset) key++;
        root.render(
          mount(I18nProvider, {
            children: mount(TimelineEditor, { ...props, key, ...patch }),
          }),
        );
      };
      window.updateVersion = () => {
        const latestNode = structuredClone(node);
        latestNode.data.timeline.tracks[0].clips[0].outPoint = 3;
        show({ latestNode });
      };
      show();
    });
    const button = async (key) =>
      page
        .getByRole("button", {
          name: await page.evaluate((k) => window.label(k), key),
          exact: true,
        })
        .first();
    const render = await button("timeline.action.renderMp4");
    const pack = await button("timeline.package.export");
    const wait = (index) =>
      page.waitForFunction((i) => requests.length > i, index);
    const reply = (index, state) =>
      page.evaluate(([i, s]) => respond(i, s), [index, state]);
    const work = page.locator(".cw-editor-work");
    const unlocked = () =>
      page.waitForFunction(
        () => !document.querySelector(".cw-editor-work").disabled,
      );
    const reset = async () => {
      await page.evaluate(() => {
        requests.length = 0;
        events.length = 0;
        show({}, true);
      });
      await unlocked();
    };
    const count = () =>
      page.evaluate(() => events.filter(([kind]) => kind !== "refresh").length);
    await page
      .locator(".cw-timeline-clip")
      .first()
      .evaluate((el) => el.click());
    const out = page
      .locator('.cw-timeline-inspector input[min="0.01"]')
      .first();
    await out.fill("1");
    await out.fill("2");
    await render.evaluate((el) => {
      el.click();
      el.click();
    });
    await wait(0);
    assert.ok(
      await work.evaluate((el) => el.disabled),
      "editing must lock before the first response",
    );
    assert.ok(await out.isDisabled());
    assert.ok(await (await button("timeline.toolbar.undo")).isDisabled());
    assert.equal(await page.evaluate(() => requests.length), 1);
    await page.locator(".cw-render-status button").click();
    await unlocked();
    await out.fill("1");
    await reply(0, "ready");
    assert.equal(await count(), 0);
    assert.equal(await out.inputValue(), "1");
    await render.click();
    await wait(1);
    await reply(1, "error");
    await page.getByText("Host unavailable").waitFor();
    await unlocked();
    await render.click();
    await wait(2);
    await reply(2, "pending");
    await wait(3);
    await reply(3, "error");
    const dialog = page.getByRole("dialog", {
      name: await page.evaluate(() => label("linkedMedia.readiness.title")),
      exact: true,
    });
    await dialog.getByText("Host unavailable").waitFor();
    await (await button("linkedMedia.actions.recheck")).click();
    await wait(4);
    await reply(4, "ready");
    const submit = await button("linkedMedia.readiness.submit");
    await submit.waitFor();
    assert.equal(await count(), 0);
    assert.ok(await work.evaluate((el) => el.disabled));
    await submit.click();
    await wait(5);
    await reply(5, "ready");
    await page.waitForFunction(() =>
      events.some(([kind]) => kind === "render"),
    );
    const events = await page.evaluate(() => window.events);
    assert.deepEqual(
      events.map(([kind]) => kind),
      ["apply", "render"],
    );
    assert.deepEqual(events[0][1], events[1][1]);
    assert.equal(events[0][1].tracks[0].clips[0].outPoint, 1);
    assert.equal(events[0][1].importedAssets.length, 0);
    for (const change of ["project", "external", "close", "cancel"]) {
      await reset();
      await render.click();
      await wait(0);
      if (change === "external") await page.evaluate(() => updateVersion());
      if (change === "project")
        await page.evaluate(() => show({ projectId: crypto.randomUUID() }));
      if (change === "close")
        await page.locator(".cw-domain-header button").last().click();
      if (change === "cancel") {
        await reply(0, "pending");
        await wait(1);
        await dialog
          .getByRole("button", {
            name: await page.evaluate(() => label("common.cancel")),
          })
          .click();
      }
      await unlocked();
      await reply(change === "cancel" ? 1 : 0, "ready");
      assert.equal(await count(), change === "close" ? 1 : 0);
    }
    await reset();
    const downloads = [];
    page.on("download", (file) => downloads.push(file.suggestedFilename()));
    await page.evaluate(() => {
      window.rejectSave = true;
    });
    await pack.click();
    await wait(0);
    await reply(0, "ready");
    await page.getByText("save refused").waitFor();
    assert.equal(downloads.length, 0);
    await page.evaluate(() => {
      window.rejectSave = false;
    });
    await pack.click();
    await wait(1);
    const downloaded = page.waitForEvent("download");
    await reply(1, "ready");
    await downloaded;
    await unlocked();
    await page.evaluate(() => updateVersion());
    await page
      .getByText(await page.evaluate(() => label("timeline.text.changed")))
      .waitFor();
    assert.ok(
      await page.evaluate(() =>
        events.every(
          ([kind, t]) => kind === "package" && !t.importedAssets.length,
        ),
      ),
    );
    // The same wait dialog protects generation. Count entries to the real
    // generation planner, with no model configured and no service calls.
    await page.route("**/api/creation/projects/**/queries", (route) =>
      route.fulfill({ json: { executions: [] } }),
    );
    await page.evaluate(async () => {
      const { useWorkspaceGeneration } =
        await import("/src/features/canvas/workspace/useWorkspaceGeneration.ts");
      const { createNode, createDocument } =
        await import("/src/features/providers/model.ts");
      const { creationClient } = await import("/src/backend/creationClient.ts");
      const doc = createDocument("check");
      const source = createNode(
        "video",
        { x: 0, y: 0 },
        { src: "opendirector-asset://" + doc.id + "/a" },
      );
      const target = createNode("video");
      doc.nodes = [source, target];
      doc.edges = [{ source: source.id, target: target.id }];
      const client = creationClient(doc.id);
      client.snapshot = { assets: [{ id: "a", storage: { kind: "linked" } }] };
      requests.length = 0;
      client.checkLinkedReadiness = (ids, imports) =>
        new Promise((resolve, reject) =>
          requests.push({ ids, imports, resolve, reject }),
        );
      window.plans = 0;
      const rt = (window.rt = {
        doc,
        historyRef: { current: { present: doc } },
        mounted: { current: true },
        generationByNode: new Map(),
        serviceRuns: { current: new Map() },
        change: () => {},
        setActiveGenerations: () => {},
        persist: async () => {
          window.attempts.push("persist");
          return true;
        },
        ready: false,
        arrivingNodes: new Set(),
        jobs: [],
        t: label,
        notify: () => {},
        backendCatalog: { connected: false, models: [] },
        referenceAssets: {
          get assets() {
            window.plans++;
            return [];
          },
        },
      });
      function Generation() {
        useWorkspaceGeneration(rt, false);
        return null;
      }
      root.render(mount(Generation, {}));
      window.generate = () => rt.runServiceGeneration(target, [source]);
      window.managedDoubleClick = async () => {
        window.attempts = [];
        client.snapshot.assets[0].storage.kind = "managed";
        client.submit = async () => {
          attempts.push("submit");
          return { status: "accepted", jobIds: ["only"] };
        };
        rt.backendCatalog.models = [
          {
            kind: "agent",
            id: "mock",
            inputRules: {
              allowedKinds: ["video"],
              maxVideos: 1,
              maxImages: 0,
              maxAudios: 0,
            },
          },
        ];
        const text = createNode("text");
        text.data.prompt = "Describe the clip";
        rt.historyRef.current.present = {
          ...doc,
          nodes: [source, text],
          edges: [{ source: source.id, target: text.id }],
        };
        await Promise.all([
          rt.prepareGeneration(text.id),
          rt.prepareGeneration(text.id),
        ]);
        return attempts;
      };
      window.textCheck = (pinned) => {
        const text = createNode("text");
        if (pinned)
          text.data.promptContent = [
            {
              type: "reference",
              binding: "asset",
              assetId: "a",
              name: "Video",
            },
          ];
        rt.historyRef.current.present = {
          ...doc,
          nodes: [source, text],
          edges: pinned ? [] : [{ source: source.id, target: text.id }],
        };
        void rt.prepareGeneration(text.id);
      };
    });
    await page.waitForFunction(() => !!rt.runServiceGeneration);
    await page.evaluate(() => {
      void generate();
      void generate();
    });
    await wait(0);
    assert.equal(await page.evaluate(() => requests.length), 1);
    await page.evaluate(() => {
      rt.cancelGenerationReadiness();
      respond(0, "ready");
    });
    assert.equal(await page.evaluate(() => plans), 0);
    await page.evaluate(() => {
      void generate();
    });
    await wait(1);
    await reply(1, "pending");
    await page.waitForFunction(
      () => rt.generationReadiness?.checking === false,
    );
    assert.equal(await page.evaluate(() => plans), 0);
    await page.evaluate(() => {
      rt.confirmGenerationReadiness();
      rt.confirmGenerationReadiness();
    });
    await wait(2);
    await reply(2, "ready");
    assert.equal(await page.evaluate(() => plans), 1);
    await page.evaluate(() => {
      void generate();
    });
    await wait(3);
    await page.evaluate(() => {
      rt.historyRef.current.present = { ...rt.doc, id: crypto.randomUUID() };
      respond(3, "ready");
    });
    assert.equal(await page.evaluate(() => plans), 1);
    for (const index of [4, 5]) {
      await page.evaluate((pinned) => textCheck(pinned), index === 5);
      await wait(index);
      assert.deepEqual(await page.evaluate((i) => requests[i].ids, index), [
        "a",
      ]);
      await page.evaluate((i) => {
        rt.cancelGenerationReadiness();
        respond(i, "ready");
      }, index);
      assert.equal(await page.evaluate(() => plans), 1);
    }

    assert.deepEqual(await page.evaluate(() => managedDoubleClick()), [
      "persist",
      "submit",
    ]);
    await page.evaluate(async () => {
      const { LinkedReadinessDialog } =
        await import("/src/features/library/LinkedReadinessDialog.tsx");
      const { I18nProvider } = await import("/src/i18n/I18nProvider.tsx");
      root.render(
        mount(I18nProvider, {
          children: mount(LinkedReadinessDialog, {
            open: true,
            projectId: rt.doc.id,
            assetIds: ["a"],
            importIds: [],
            onCancel: () => {},
            onSubmit: () => {
              throw Error("unexpected submit");
            },
            onRelinkAsset: async () => {
              throw Error("relink refused");
            },
          }),
        }),
      );
    });
    await wait(6);
    await page.evaluate(() =>
      requests[6].resolve({
        overall: "failed",
        ready: false,
        imports: [],
        assets: [{ assetId: "a", availability: "offline", name: "Offline" }],
      }),
    );
    await (await button("linkedMedia.actions.relink")).click();
    await page.getByText("relink refused").waitFor();
    assert.equal(await submit.count(), 0);
    await page.evaluate(async () => {
      const { LinkedArchivePreflightDialog } =
        await import("/src/features/library/LinkedMediaDialogs.tsx");
      const { I18nProvider } = await import("/src/i18n/I18nProvider.tsx");
      root.render(
        mount(I18nProvider, {
          children: mount(LinkedArchivePreflightDialog, {
            open: true,
            linkedAssets: [
              { assetId: "a", name: "Used.mp4", kind: "video", size: 200 },
            ],
            totalBytes: 200,
            onCancel: () => {},
            onConsolidateAndExport: () => {
              window.confirmed = true;
            },
          }),
        }),
      );
    });
    const copy = await button(
      "linkedMedia.archivePreflight.consolidateAndExport",
    );
    await copy.waitFor();
    assert.ok(await copy.isDisabled());
    assert.equal(
      await page
        .getByRole("dialog")
        .evaluate((el) => getComputedStyle(el).position),
      "fixed",
    );
    await page.getByRole("checkbox").check();
    await copy.click();
    assert.ok(await page.evaluate(() => window.confirmed));
    assert.deepEqual(errors, []);
    console.log(locale, "linked timeline submission passed");
    await page.close();
  }
} finally {
  await browser.close();
}
