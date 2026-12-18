import assert from "node:assert/strict";
import test from "node:test";
import { ApiError } from "../../../apps/web/src/backend/api.ts";
import {
  canvasArchiveAssetIds,
  performCanvasArchiveExport,
  performCanvasArchiveImport,
} from "../../../apps/web/src/features/canvas/workspace/workspaceArchiveTransfer.ts";

import { buildCanvasArchiveFixture } from "./canvasArchiveFixture.ts";
import { createDocument, createNode } from "../../../apps/web/src/features/providers/model.ts";
import { createZip, needsStreamingZip } from "../../../apps/web/src/features/library/zipArchive.ts";
import { importWorkspaceDocument } from "../../../apps/web/src/backend/workspace.ts";

// A large file must be sent as a Blob, never buffered or reparsed by the page.
class LargeArchive extends Blob {
  override get size() { return 10 * 1024 ** 3; }
  override async arrayBuffer(): Promise<ArrayBuffer> { throw new Error("whole-file read"); }
}

function prepared() {
  const document = createDocument("Imported");
  document.nodes = [createNode("image", { x: 0, y: 0 }, { src: "assets/photo.png" })];
  return {
    preparationId: crypto.randomUUID(),
    document,
    manifest: {
      magic: "opendirector-canvas", formatVersion: 2,
      assets: [{ path: "assets/photo.png", mimeType: "image/png", kind: "image" }],
    },
  };
}

test("stream preparation preserves Host errors without fallback or project writes", async (t) => {
  for (const [status, code] of [
    [422, "archive_integrity_error"], [403, "source_access_denied"],
    [409, "command_conflict"], [413, "invalid_input"], [507, "storage_unavailable"],
  ] as const) {
    const stub = t.mock.method(globalThis, "fetch", async () =>
      Response.json({ detail: "Rejected", code }, { status }));
    await assert.rejects(performCanvasArchiveImport({
      archive: new LargeArchive(), importWorkspaceDocument,
      switchDocument: async () => assert.fail("must not switch"),
    }), (err: unknown) => err instanceof ApiError &&
      err.status === status && err.code === code && err.message === "Rejected");
    assert.equal(stub.mock.callCount(), 1);
    stub.mock.restore();
  }
});

for (const outcome of ["invalid", "missing", "busy", "save failed", "load failed", "ok"]) {
  test("stream import releases preparation after " + outcome, async (t) => {
    const payload = prepared();
    if (outcome === "invalid") payload.document.id = "";
    if (outcome === "missing") payload.manifest.assets = [];
    const events: string[] = [];
    const archive = new LargeArchive();
    t.mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
      const path = "/api/creation/canvas-archive/import";
      if (init.method === "DELETE") {
        assert.equal(url, path + "/" + payload.preparationId);
        events.push("release");
        return new Response(null, { status: 204 });
      }
      assert.equal(url, path);
      assert.equal(init.method, "PUT");
      assert.equal(init.body, archive);
      assert.ok(!new Headers(init.headers).has("X-OpenDirector-Operation-Id"));
      events.push("prepare");
      return Response.json(payload);
    });
    const result = performCanvasArchiveImport({
      archive,
      switchDocument: async (load, fit, throwOnFailure) => {
        assert.ok(fit && throwOnFailure);
        events.push("switch");
        if (outcome === "busy") return false;
        if (outcome === "save failed") throw new Error(outcome);
        await load();
        return true;
      },
      importWorkspaceDocument: async (doc, media) => {
        events.push("import");
        assert.equal(media?.entries.get(doc.nodes[0]!.data.src!)?.path, "assets/photo.png");
        assert.ok(!JSON.stringify(doc).includes(payload.preparationId));
        if (outcome === "load failed") throw new Error(outcome);
        return doc;
      },
    });
    if (outcome === "ok" || outcome === "busy")
      assert.deepEqual(await result, { title: "Imported", assets: 1, switched: outcome === "ok" });
    else await assert.rejects(result);
    assert.deepEqual(events, [
      "prepare",
      ...(["invalid", "missing"].includes(outcome) ? [] : ["switch"]),
      ...(["ok", "load failed"].includes(outcome) ? ["import"] : []),
      "release",
    ]);
  });
}

test("ordinary text-only packages stay in the existing reader", async (t) => {
  const document = createDocument("Local");
  document.nodes = [createNode("text", { x: 0, y: 0 }, { text: "example", src: "" })];
  const { blob } = await buildCanvasArchiveFixture(document);
  t.mock.method(globalThis, "fetch", async () => assert.fail("unexpected request"));
  const result = await performCanvasArchiveImport({
    archive: blob,
    switchDocument: async (load) => { await load(); return true; },
    importWorkspaceDocument: async (doc, media) => {
      assert.equal(media, undefined);
      assert.equal(doc.nodes[0]!.data.text, "example");
      return doc;
    },
  });
  assert.deepEqual(result, { title: "Local", assets: 0, switched: true });
});

test("ZIP64 and small packages declaring large expanded sizes route to the Host before inflation", async () => {
  const file = await createZip([{ path: "manifest.json", data: new Uint8Array(16) }]);
  const buffer = await file.arrayBuffer();
  const view = new DataView(buffer);
  const central = view.getUint32(buffer.byteLength - 6, true);
  view.setUint16(central + 6, 45, true);
  assert.ok(await needsStreamingZip(new Blob([buffer])));
  view.setUint16(central + 6, 20, true);
  view.setUint32(central + 24, 1024 ** 3, true);
  assert.ok(await needsStreamingZip(new Blob([buffer])));
});

test("F5 frontend export: does not trigger download when prepareExport rejects", async () => {
  let downloads = 0;
  await assert.rejects(
    () =>
      performCanvasArchiveExport({
        prepareExport: async () => {
          throw new ApiError("Unresolved staged media", 422, "archive_unresolved_media");
        },
        exportUrl: (id) => `/api/creation/projects/p1/canvas-archive/export?export_id=${id}`,
        triggerDownload: () => {
          downloads += 1;
        },
      }),
    (err: unknown) => err instanceof ApiError && err.code === "archive_unresolved_media",
  );
  assert.equal(downloads, 0);
});

test("a corrupt PNG in an ordinary archive is inspected before switching the workspace", async (t) => {
  const doc = createDocument("bad media");
  doc.nodes = [createNode("image", { x: 0, y: 0 }, { src: "data:image/png;base64,YmFk", title: "bad.png" })];
  const { blob } = await buildCanvasArchiveFixture(doc);
  let switched = false;
  const calls = t.mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
    assert.equal(url, "/api/creation/canvas-archive/import");
    assert.equal(init.body, blob);
    return Response.json({ detail: "invalid PNG", code: "image_decode" }, { status: 422 });
  });
  await assert.rejects(performCanvasArchiveImport({
    archive: blob, importWorkspaceDocument,
    switchDocument: async () => { switched = true; return false; },
  }), /invalid PNG/);
  assert.equal(switched, false);
  assert.equal(calls.mock.callCount(), 1);
});

test("archive dependencies include hidden timeline resources but never unrelated project assets or prompts", () => {
  const doc = createDocument("Referenced media");
  const src = (id: string) => "opendirector-asset://" + doc.id + "/" + id;
  const timeline = createNode("timeline");
  timeline.data.timeline!.importedAssets = [
    { id: "library", kind: "video", title: "library", src: src("b") },
  ];
  doc.hiddenNodes = [timeline];
  doc.nodes = [
    createNode("image", { x: 0, y: 0 }, { src: src("a"), prompt: src("unrelated") }),
    createNode("text", { x: 0, y: 0 }, { generationEvidence: { output: src("note"), references: {} } }),
  ];
  assert.deepEqual([...canvasArchiveAssetIds(doc)], ["a", "b"]);
});

test("archive dependencies also collect crop, layer, task mask, and web motion asset URLs", () => {
  const doc = createDocument("Rich media");
  const src = (id: string) => "opendirector-asset://" + doc.id + "/" + id;
  doc.nodes = [
    createNode("image", { x: 0, y: 0 }, {
      src: src("base"),
      imageCrop: { src: src("crop"), x: 0, y: 0, width: 1, height: 1 },
      layers: {
        width: 100,
        height: 100,
        layers: [
          {
            id: "l1",
            name: "Layer",
            visible: true,
            locked: false,
            opacity: 1,
            blendMode: "normal",
            x: 0,
            y: 0,
            width: 100,
            height: 100,
            rotation: 0,
            content: { kind: "image", src: src("layer-img") },
          },
        ],
      },
      taskDraft: {
        tool: "remove",
        selection: { kind: "mask", maskDataUrl: src("mask-img") },
      },
    } as Record<string, unknown>),
    createNode("motion", { x: 200, y: 0 }, {
      motion: {
        width: 1920,
        height: 1080,
        fps: 30,
        duration: 5,
        web: {
          version: 1,
          baseWidth: 1920,
          baseHeight: 1080,
          html: `<img src="${src("web-html")}" />`,
          css: `.bg { background-image: url("${src("web-css")}"); }`,
          script: `const u = "${src("web-js")}";`,
          theme: {},
        },
      },
    } as Record<string, unknown>),
  ];
  assert.deepEqual(
    [...canvasArchiveAssetIds(doc)].sort(),
    ["base", "crop", "layer-img", "mask-img", "web-css", "web-html", "web-js"],
  );
});

test("motion preflight deduplicates project routes and excludes foreign and library assets", () => {
  const doc = createDocument("Motion routes");
  const route = "/api/creation/projects/" + doc.id + "/assets/";
  const first = crypto.randomUUID();
  const second = crypto.randomUUID();
  const foreign = crypto.randomUUID();
  doc.nodes = [createNode("motion", { x: 0, y: 0 }, {
    motion: {
      web: {
        html: '<img src="' + route + first + '/content?x=1">',
        css: 'div { background: url(' + route + second + '/browser-image) }',
        script: [
          'opendirector-asset://' + doc.id + '/' + first,
          'opendirector-asset://' + foreign + '/' + foreign,
          '/api/creation/projects/' + foreign + '/assets/' + foreign + '/content',
          '/api/library/items/' + foreign + '/content',
        ].join(" "),
      },
    },
  } as Record<string, unknown>)];
  assert.deepEqual([...canvasArchiveAssetIds(doc)], [first, second]);
});
