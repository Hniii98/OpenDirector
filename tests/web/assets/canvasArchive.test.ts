import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import {
  readCanvasArchive,
  restoreCanvasArchive,
  type ArchiveMedia,
} from "../../../apps/web/src/features/library/canvasArchive.ts";
import { buildCanvasArchiveFixture } from "./canvasArchiveFixture.ts";
import { createDocument, createNode } from "../../../apps/web/src/features/providers/model.ts";
import { crc32, createZip, readZip } from "../../../apps/web/src/features/library/zipArchive.ts";

interface Entry {
  name: string;
  method: number;
  bytes: Uint8Array;
  storedCrc: number;
}

/** Reads a stored-or-deflated ZIP through its central directory. */
async function openEntries(blob: Blob): Promise<Entry[]> {
  const buffer = await blob.arrayBuffer();
  const view = new DataView(buffer);
  const bytes = new Uint8Array(buffer);
  let end = -1;
  for (let index = bytes.length - 22; index >= 0; index--)
    if (view.getUint32(index, true) === 0x06054b50) {
      end = index;
      break;
    }
  assert.notEqual(end, -1, "archive has no end-of-central-directory record");
  const count = view.getUint16(end + 10, true);
  assert.equal(view.getUint16(end + 8, true), count);
  let offset = view.getUint32(end + 16, true);
  const entries: Entry[] = [];
  for (let index = 0; index < count; index++) {
    assert.equal(
      view.getUint32(offset, true),
      0x02014b50,
      "bad central header",
    );
    const method = view.getUint16(offset + 10, true);
    const storedCrc = view.getUint32(offset + 16, true);
    const compressedSize = view.getUint32(offset + 20, true);
    const nameLength = view.getUint16(offset + 28, true);
    const extraLength = view.getUint16(offset + 30, true);
    const commentLength = view.getUint16(offset + 32, true);
    const local = view.getUint32(offset + 42, true);
    const name = new TextDecoder().decode(
      bytes.subarray(offset + 46, offset + 46 + nameLength),
    );
    assert.equal(view.getUint32(local, true), 0x04034b50, "bad local header");
    const start =
      local +
      30 +
      view.getUint16(local + 26, true) +
      view.getUint16(local + 28, true);
    const raw = bytes.subarray(start, start + compressedSize);
    const payload =
      method === 0
        ? raw
        : new Uint8Array(
            await new Response(
              new Blob([raw as BlobPart])
                .stream()
                .pipeThrough(new DecompressionStream("deflate-raw")),
            ).arrayBuffer(),
          );
    entries.push({ name, method, bytes: payload, storedCrc });
    offset += 46 + nameLength + extraLength + commentLength;
  }
  return entries;
}

const decode = (entry: Entry) => new TextDecoder().decode(entry.bytes);

test("archive reads carry the original MIME type and propagate missing-original errors", async () => {
  const document = createDocument("HEIF");
  document.nodes = [createNode("image", undefined, { src: "blob:preview", mimeType: "image/heif" })];
  await assert.rejects(buildCanvasArchiveFixture(document, { read: async (src, mimeType) => {
    assert.equal(src, "blob:preview");
    assert.equal(mimeType, "image/heif");
    throw Error("original unavailable");
  } }), /original unavailable/);
});

test("canvas archive separates media files from the document and names itself .canvas", async () => {
  const document = createDocument("断不了情根");
  const image = createNode(
    "image",
    { x: 10, y: 20 },
    {
      src: "data:image/jpeg;base64,aGVsbG8=",
      mimeType: "image/jpeg",
      title: "女王1.jpg",
    },
  );
  const video = createNode(
    "video",
    { x: 400, y: 20 },
    {
      src: "data:video/mp4;base64,dmlkZW8=",
      mimeType: "video/mp4",
      title: "原版_时长裁剪.mp4",
    },
  );
  document.nodes = [image, video];
  const now = new Date("2026-11-02T01:30:18.000Z");
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        {
          type: /^data:([^;]+)/.exec(src)![1],
        },
      ),
    now,
  });
  assert.equal(archive.filename, "断不了情根.canvas");
  assert.equal(archive.blob.type, "application/zip");
  const entries = await openEntries(archive.blob);
  assert.deepEqual(
    entries.map((entry) => entry.name),
    [
      "manifest.json",
      "canvas.json",
      "assets/女王1.jpg",
      "assets/原版_时长裁剪.mp4",
    ],
  );
  const manifest = JSON.parse(decode(entries[0]!));
  assert.deepEqual(manifest, {
    magic: "opendirector-canvas",
    formatVersion: 2,
    name: "断不了情根",
    exportedAt: "2026-11-02T01:30:18.000Z",
    document: "canvas.json",
    assets: manifest.assets,
  });
  assert.deepEqual(
    manifest.assets.map(
      (asset: { path: string; mimeType: string; byteSize: number }) => [
        asset.path,
        asset.mimeType,
        asset.byteSize,
      ],
    ),
    [
      ["assets/女王1.jpg", "image/jpeg", 5],
      ["assets/原版_时长裁剪.mp4", "video/mp4", 5],
    ],
  );
  const contents: Record<string, string> = {
    "assets/女王1.jpg": "hello",
    "assets/原版_时长裁剪.mp4": "video",
  };
  for (const asset of manifest.assets as { path: string; sha256: string }[])
    assert.equal(
      asset.sha256,
      createHash("sha256")
        .update(Buffer.from(contents[asset.path]!))
        .digest("hex"),
      asset.path,
    );
  const saved = JSON.parse(decode(entries[1]!));
  assert.equal(saved.nodes[0].data.src, "assets/女王1.jpg");
  assert.equal(saved.nodes[1].data.src, "assets/原版_时长裁剪.mp4");
  assert.equal(saved.title, "断不了情根");
  assert.doesNotMatch(decode(entries[1]!), /data:(image|video)\//);
  assert.deepEqual(
    [...entries[2]!.bytes],
    [...new TextEncoder().encode("hello")],
  );
  for (const entry of entries)
    assert.equal(entry.storedCrc, crc32(entry.bytes), `${entry.name} checksum`);
  const compressed = entries
    .filter((entry) => entry.method === 8)
    .map((entry) => entry.name);
  assert.deepEqual(compressed, ["manifest.json", "canvas.json"]);
});

test("identical media bytes are stored once even under different references", async () => {
  const document = createDocument("去重");
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      {
        src: "data:image/jpeg;base64,aGVsbG8=",
        mimeType: "image/jpeg",
        title: "女王1.jpg",
      },
    ),
    createNode(
      "image",
      { x: 300, y: 0 },
      {
        src: "data:image/webp;base64,aGVsbG8=",
        mimeType: "image/webp",
        title: "女王2.webp",
      },
    ),
  ];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob([
        Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0)),
      ]),
  });
  const entries = await openEntries(archive.blob);
  assert.deepEqual(archive.assets, ["assets/女王1.jpg"]);
  assert.deepEqual(
    entries.map((entry) => entry.name),
    ["manifest.json", "canvas.json", "assets/女王1.jpg"],
  );
  const saved = JSON.parse(decode(entries[1]!));
  assert.deepEqual(
    saved.nodes.map((node: { data: { src: string } }) => node.data.src),
    ["assets/女王1.jpg", "assets/女王1.jpg"],
  );
});

test("temporary object URLs are read once per source and never leave blob references behind", async () => {
  const document = createDocument("临时素材");
  const source = "blob:http://127.0.0.1:8000/7c1f0f6e";
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      { src: source, mimeType: "image/png", title: "原版.png" },
    ),
    createNode(
      "image",
      { x: 300, y: 0 },
      { src: source, mimeType: "image/png", title: "副本.png" },
    ),
  ];
  const reads: string[] = [];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) => {
      reads.push(src);
      return new Blob([new TextEncoder().encode("bytes")], {
        type: "image/png",
      });
    },
  });
  assert.deepEqual(reads, [source]);
  const entries = await openEntries(archive.blob);
  const saved = decode(entries[1]!);
  assert.doesNotMatch(saved, /blob:/);
  assert.deepEqual(
    JSON.parse(saved).nodes.map(
      (node: { data: { src: string } }) => node.data.src,
    ),
    ["assets/原版.png", "assets/原版.png"],
  );
});

test("an unreadable asset aborts the export instead of writing an incomplete archive", async () => {
  const document = createDocument("失败");
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      {
        src: "blob:http://127.0.0.1:8000/missing",
        mimeType: "image/png",
        title: "丢失.png",
      },
    ),
  ];
  await assert.rejects(
    buildCanvasArchiveFixture(document, {
      read: async () => {
        throw new Error("无法读取画布素材，未导出不完整的副本。");
      },
    }),
    /未导出不完整的副本/,
  );
});

test("adopted generation outputs are exported as asset files too", async () => {
  const document = createDocument("证据");
  const output = "data:video/mp4;base64,b3V0cHV0";
  document.nodes = [
    createNode(
      "video",
      { x: 0, y: 0 },
      {
        src: "data:video/mp4;base64,c291cmNl",
        mimeType: "video/mp4",
        title: "视频 2",
        generationEvidence: {
          output,
          references: { "reference-1": "asset-1" },
        },
      },
    ),
  ];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        {
          type: "video/mp4",
        },
      ),
  });
  const entries = await openEntries(archive.blob);
  assert.deepEqual(archive.assets, [
    "assets/视频_2.mp4",
    "assets/视频_2-2.mp4",
  ]);
  const saved = JSON.parse(decode(entries[1]!));
  assert.equal(saved.nodes[0].data.src, "assets/视频_2.mp4");
  assert.equal(
    saved.nodes[0].data.generationEvidence.output,
    "assets/视频_2-2.mp4",
  );
  assert.deepEqual(saved.nodes[0].data.generationEvidence.references, {
    "reference-1": "asset-1",
  });
});

test("an exported archive imports back with its media, settings and edges", async () => {
  const document = createDocument("往返");
  const image = createNode(
    "image",
    { x: 0, y: 0 },
    {
      src: "data:image/jpeg;base64,aGVsbG8=",
      mimeType: "image/jpeg",
      title: "女王1.jpg",
    },
  );
  const video = createNode(
    "video",
    { x: 400, y: 0 },
    {
      src: "data:video/mp4;base64,dmlkZW8=",
      mimeType: "video/mp4",
      title: "原版.mp4",
    },
  );
  document.nodes = [image, video];
  document.edges = [
    {
      id: "edge-1",
      source: image.id,
      target: video.id,
      sourceHandle: null,
      targetHandle: "reference",
    },
  ];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        { type: /^data:([^;]+)/.exec(src)![1] },
      ),
  });
  const contents = await readCanvasArchive(archive.blob);
  assert.equal(contents.assets, 2);
  assert.deepEqual(contents.document, document);
});

test("a generation node keeps the provenance its picture was exported with", async () => {
  const document = createDocument("生成节点往返");
  // The node the importer used to fabricate a materialOverride for.
  const generated = createNode(
    "image",
    { x: 0, y: 0 },
    {
      src: "data:image/png;base64,aGVsbG8=",
      mimeType: "image/png",
      title: "图片生成.png",
      mediaRole: "generation",
      generationProvenance: {
        source: "generated",
        jobId: "6f1d1f3e-0000-4000-8000-000000000000",
        inputFingerprint: "a".repeat(64),
      },
    },
  );
  // A plain upload must not pick up someone else's provenance.
  const uploaded = createNode(
    "image",
    { x: 400, y: 0 },
    {
      src: "data:image/jpeg;base64,d29ybGQ=",
      mimeType: "image/jpeg",
      title: "素材.jpg",
      mediaRole: "asset",
    },
  );
  document.nodes = [generated, uploaded];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        { type: /^data:([^;]+)/.exec(src)![1] },
      ),
  });
  const contents = await readCanvasArchive(archive.blob);

  const generatedUrl = (contents.document.nodes[0]!.data as { src: string })
    .src;
  const uploadedUrl = (contents.document.nodes[1]!.data as { src: string }).src;
  assert.deepEqual(contents.provenance.get(generatedUrl), {
    source: "generated",
    jobId: "6f1d1f3e-0000-4000-8000-000000000000",
    inputFingerprint: "a".repeat(64),
  });
  assert.equal(contents.provenance.has(uploadedUrl), false);
});

test("a version 1 archive still imports, without inventing provenance", async () => {
  const document = createDocument("旧包");
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      {
        src: "data:image/png;base64,aGVsbG8=",
        mimeType: "image/png",
        title: "旧图.png",
        mediaRole: "generation",
      },
    ),
  ];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async (src) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        { type: /^data:([^;]+)/.exec(src)![1] },
      ),
  });
  // Rewrite the manifest the way a v1 exporter would have written it.
  const files = await readZip(archive.blob);
  const manifest = JSON.parse(
    new TextDecoder().decode(files.get("manifest.json")!),
  );
  manifest.formatVersion = 1;
  for (const asset of manifest.assets) delete asset.provenance;
  const rebuilt = await createZip(
    [
      {
        path: "manifest.json",
        data: new TextEncoder().encode(JSON.stringify(manifest)),
        compress: true,
      },
      { path: "canvas.json", data: files.get("canvas.json")! },
      ...[...files.entries()]
        .filter(([path]) => path.startsWith("assets/"))
        .map(([path, data]) => ({ path, data })),
    ],
    new Date(),
  );
  const contents = await readCanvasArchive(rebuilt);
  assert.equal(contents.assets, 1);
  assert.equal(contents.provenance.size, 0);
});

test("import reports missing assets, foreign archives and newer formats", async () => {
  const document = createDocument("损坏");
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      {
        src: "data:image/png;base64,aGVsbG8=",
        mimeType: "image/png",
        title: "女王1.png",
      },
    ),
  ];
  const archive = await buildCanvasArchiveFixture(document, {
    read: async () =>
      new Blob([Uint8Array.from(atob("aGVsbG8="), (c) => c.charCodeAt(0))], {
        type: "image/png",
      }),
  });
  const entries = await openEntries(archive.blob);
  const manifest = JSON.parse(decode(entries[0]!));
  const saved = JSON.parse(decode(entries[1]!));
  const build = (next: Record<string, unknown>, media: [string, string][]) =>
    createZip([
      {
        path: "manifest.json",
        data: new TextEncoder().encode(
          JSON.stringify({ ...manifest, ...next }),
        ),
        compress: true,
      },
      {
        path: "canvas.json",
        data: new TextEncoder().encode(JSON.stringify(saved)),
        compress: true,
      },
      ...media.map(([path, text]) => ({
        path,
        data: new TextEncoder().encode(text),
      })),
    ]);

  await assert.rejects(
    readCanvasArchive(await build({}, [])),
    /画布引用的素材缺失：assets\/女王1\.png/,
  );
  await assert.rejects(
    readCanvasArchive(await build({ magic: "minimax-hub-project" }, [])),
    /这不是 OpenDirector 画布压缩包/,
  );
  await assert.rejects(
    readCanvasArchive(await build({ formatVersion: 99 }, [])),
    /更新版本的 OpenDirector 导出/,
  );
  await assert.rejects(
    readCanvasArchive(new Blob([new TextEncoder().encode("not a zip")])),
    /不是有效的 \.canvas 压缩包/,
  );
});

test("zip reading verifies checksums and rejects damaged entries", async () => {
  const blob = await createZip([
    {
      path: "canvas.json",
      data: new TextEncoder().encode('{"version":1}'),
      compress: true,
    },
    { path: "assets/a.bin", data: new Uint8Array([1, 2, 3]) },
  ]);
  const files = await readZip(blob);
  assert.deepEqual([...files.keys()], ["canvas.json", "assets/a.bin"]);
  assert.equal(
    new TextDecoder().decode(files.get("canvas.json")!),
    '{"version":1}',
  );
  assert.deepEqual([...files.get("assets/a.bin")!], [1, 2, 3]);

  const bytes = new Uint8Array(await blob.arrayBuffer());
  const text = new TextDecoder("latin1").decode(bytes);
  const start = text.indexOf("assets/a.bin") + "assets/a.bin".length;
  bytes[start] = bytes[start]! ^ 0xff;
  await assert.rejects(readZip(bytes), /校验失败|已损坏/);
});

function textDocument() {
  const document = createDocument("Text archive");
  const node = createNode("timeline");
  const asset = (id: string, kind: "file" | "text") => ({
    assetId: id,
    revision: 1,
    fingerprint: `sha256:${"a".repeat(64)}`,
    kind,
  });
  node.data.timeline!.fonts = [
    {
      id: "font-a",
      title: "Font.otf",
      src: "data:font/otf;base64,AQID",
      mimeType: "font/otf",
      asset: asset("00000000-0000-0000-0000-000000087601", "file"),
    },
    {
      id: "font-b",
      title: "Font.otf",
      src: "data:font/otf;base64,AQID",
      mimeType: "font/otf",
      asset: asset("00000000-0000-0000-0000-000000087602", "file"),
    },
  ];
  node.data.timeline!.overlays = ["a", "b"].map((id, index) => ({
    id,
    text: "中 English",
    start: 0,
    end: 1,
    x: 0,
    y: 0,
    maxWidth: 1,
    fontId: `font-${id}`,
    style: {
      fontSize: 24,
      color: "#FFFFFF",
      align: "left" as const,
      lineHeight: 1,
    },
    source: {
      title: "Source.txt",
      src: "data:text/plain;base64,5Y6f5aeL5q2j5paH",
      mimeType: "text/plain",
      asset: asset(`00000000-0000-0000-0000-00000008760${index + 3}`, "text"),
    },
  }));
  document.nodes = [node];
  return document;
}

async function rebuildArchive(
  blob: Blob,
  change: (files: Map<string, Uint8Array>) => void,
) {
  const files = await readZip(blob);
  change(files);
  return createZip([...files].map(([path, data]) => ({ path, data })));
}

test("text canvas v3 preserves bytes, font slots and source identities while removing only restored foreign View refs", async () => {
  const document = textDocument();
  const sourceBlob = URL.createObjectURL(
    new Blob(["原始正文"], { type: "text/plain" }),
  );
  const fontBlob = URL.createObjectURL(
    new Blob([new Uint8Array([1, 2, 3])], { type: "font/otf" }),
  );
  document.nodes[0]!.data.timeline!.fonts![1]!.src = fontBlob;
  document.nodes[0]!.data.timeline!.overlays![1]!.source!.src = sourceBlob;
  try {
    const archive = await buildCanvasArchiveFixture(document);
    const files = await readZip(archive.blob);
    const manifest = JSON.parse(
      new TextDecoder().decode(files.get("manifest.json")),
    );
    assert.equal(manifest.formatVersion, 3);
    assert.deepEqual(manifest.requiredCapabilities, ["timeline.text.v1"]);
    assert.equal(archive.assets.length, 2, "same bytes share physical files");
    const restored = (await readCanvasArchive(archive.blob)).document.nodes[0]!
      .data.timeline!;
    assert.deepEqual(
      restored.fonts!.map((font) => font.id),
      ["font-a", "font-b"],
    );
    for (const font of restored.fonts!) {
      assert.equal(font.asset, undefined);
      assert.deepEqual(
        new Uint8Array(await (await fetch(font.src!)).arrayBuffer()),
        new Uint8Array([1, 2, 3]),
      );
    }
    for (const overlay of restored.overlays!) {
      assert.equal(overlay.source!.asset, undefined);
      assert.equal(
        await (await fetch(overlay.source!.src!)).text(),
        "原始正文",
      );
      assert.equal(overlay.text, "中 English");
    }
    assert.equal(
      document.nodes[0]!.data.timeline!.fonts![0]!.asset!.assetId,
      "00000000-0000-0000-0000-000000087601",
    );
  } finally {
    URL.revokeObjectURL(sourceBlob);
    URL.revokeObjectURL(fontBlob);
  }
});

test("canvas rejects unsupported text capabilities before document parsing and rejects unmarked text", async () => {
  const archive = await buildCanvasArchiveFixture(textDocument());
  const editManifest = (patch: object, invalidDocument = false) =>
    rebuildArchive(archive.blob, (files) => {
      const manifest = JSON.parse(
        new TextDecoder().decode(files.get("manifest.json")),
      );
      files.set(
        "manifest.json",
        new TextEncoder().encode(JSON.stringify({ ...manifest, ...patch })),
      );
      if (invalidDocument)
        files.set("canvas.json", new TextEncoder().encode("invalid JSON"));
    });
  await assert.rejects(
    readCanvasArchive(
      await editManifest(
        { requiredCapabilities: ["timeline.future.v9"] },
        true,
      ),
    ),
    /能力|capability/,
  );
  for (const patch of [
    { requiredCapabilities: [] },
    { requiredCapabilities: "timeline.text.v1" },
    { formatVersion: 2, requiredCapabilities: undefined },
  ])
    await assert.rejects(readCanvasArchive(await editManifest(patch)));
});

test("canvas text resources must have bytes and fail on missing or damaged bundled files", async () => {
  const document = textDocument();
  delete document.nodes[0]!.data.timeline!.fonts![0]!.src;
  await assert.rejects(buildCanvasArchiveFixture(document), /字体|font/);
  const archive = await buildCanvasArchiveFixture(textDocument());
  const missing = await rebuildArchive(archive.blob, (files) => {
    files.delete(archive.assets[0]!);
  });
  await assert.rejects(readCanvasArchive(missing), /素材缺失|missing/);
  const damaged = await rebuildArchive(archive.blob, (files) => {
    files.set(archive.assets[0]!, new Uint8Array([9, 8, 7]));
  });
  await assert.rejects(readCanvasArchive(damaged), /校验|integrity/);
});

for (const streaming of [false, true])
test((streaming ? "Host" : "inline") + " restored same-byte sources register distinct target identities and reuse them", async () => {
  const { readFileSync } = await import("node:fs");
  const { CreationClient } = await import("../../../apps/web/src/backend/creationClient.ts");
  const { CreationProjection } =
    await import("../../../apps/web/src/backend/creationProjection.ts");
  const source = textDocument();
  // A third slot intentionally shares the first logical resource.
  source.nodes[0]!.data.timeline!.fonts!.push({
    ...source.nodes[0]!.data.timeline!.fonts![0]!,
    id: "font-shared",
  });
  const { blob } = await buildCanvasArchiveFixture(source);
  const files = await readZip(blob);
  const readJson = (path: string) => JSON.parse(new TextDecoder().decode(files.get(path)));
  const manifest = readJson("manifest.json");
  for (const entry of manifest.assets)
    entry.kind = entry.mimeType.startsWith("text/") ? "text" : "file";
  const media: ArchiveMedia | undefined = streaming
    ? { preparationId: crypto.randomUUID(), entries: new Map() }
    : undefined;
  const restored = (media
    ? await restoreCanvasArchive(manifest, readJson, media)
    : await readCanvasArchive(blob)).document;
  const snapshot = JSON.parse(
    readFileSync(
      new URL("../../fixtures/creation-project.json", import.meta.url),
      "utf8",
    ),
  );
  for (const key of [
    "assets",
    "canvasItems",
    "editorDocuments",
    "generationSpecs",
    "references",
    "jobs",
    "results",
  ])
    snapshot[key] = [];
  const client = new CreationClient(snapshot.project.id);
  client.install(snapshot);
  const projection = new CreationProjection(client);
  const baseline = createDocument();
  baseline.id = client.id;
  projection.baseline = baseline;
  projection.basis = snapshot;
  restored.id = client.id;
  const uploads: { id: string; body: Uint8Array; kind: string }[] = [];
  let nextId = 1;
  const upload: typeof client.importBlob = async (blob, _name, kind) => {
    const id = `00000000-0000-0000-0000-${String(nextId++).padStart(12, "0")}`;
    const body = new Uint8Array(await blob.arrayBuffer());
    uploads.push({ id, body, kind });
    const fingerprint = `sha256:${createHash("sha256").update(body).digest("hex")}`;
    return { assetId: id, revision: 1, fingerprint, kind };
  };
  client.importBlob = async (...args) => {
    assert.equal(streaming, false);
    return upload(...args);
  };
  client.importArchiveEntry = async (id, entry, kind, handle) => {
    assert.equal(id, media!.preparationId);
    return upload(new Blob([files.get(entry)! as BlobPart]), entry, kind, handle);
  };
  const first = await projection.prepare(restored, media);
  const created = first.operations.find((op) => op.type === "editor.create")!;
  assert.equal(created.type, "editor.create");
  const timeline = created.payload.document;
  assert.equal(timeline.kind, "timeline");
  if (timeline.kind !== "timeline") throw new Error("Missing timeline");
  const fonts = timeline.data.fonts!;
  assert.notEqual(fonts[0]!.asset.assetId, fonts[1]!.asset.assetId);
  assert.equal(fonts[0]!.asset.assetId, fonts[2]!.asset.assetId);
  assert.notEqual(
    timeline.data.overlays![0]!.sourceAsset!.assetId,
    timeline.data.overlays![1]!.sourceAsset!.assetId,
  );
  assert.equal(uploads.length, 4);
  assert.deepEqual(
    uploads
      .filter((entry) => entry.kind === "file")
      .map((entry) => [...entry.body]),
    [
      [1, 2, 3],
      [1, 2, 3],
    ],
  );
  assert.doesNotMatch(JSON.stringify(timeline), /importIdentity|00000008760|urn:uuid:|assets\//);
  await projection.prepare(restored, media);
  assert.equal(
    uploads.length,
    4,
    "repeated save preparation reuses registered target refs",
  );
  const conflict = structuredClone(restored);
  conflict.nodes[0]!.data.timeline!.fonts![0]!.src =
    "data:font/otf;base64,CQgH";
  await assert.rejects(projection.prepare(conflict, media), /冲突|conflicting/);
  assert.equal(
    uploads.length,
    4,
    "conflicting immutable source input never registers another target",
  );
});

test("imported media is byte-identical at every padding and chunk boundary", async () => {
  // Sizes that end mid-group (padding), land on a group, and cross the 32 KB
  // blocks the encoder used to concatenate. `Buffer` is a separate decoder,
  // so it can only agree with the archive if the encoder wrote valid base64.
  const sizes = [0, 1, 2, 3, 4, 5, 6, 7, 32767, 32768, 32769, 65537, 200003];
  for (const size of sizes) {
    const bytes = new Uint8Array(size);
    for (let index = 0; index < size; index++)
      bytes[index] = (index * 31 + 7) % 256;
    const document = createDocument(`边界 ${size}`);
    document.nodes = [
      createNode("image", { x: 0, y: 0 }, {
        src: `data:image/png;base64,${Buffer.from(bytes).toString("base64")}`,
        mimeType: "image/png",
        title: "边界.png",
      }),
    ];
    const archive = await buildCanvasArchiveFixture(document, {
      read: async () => new Blob([bytes as BlobPart], { type: "image/png" }),
    });
    const contents = await readCanvasArchive(archive.blob);
    const restored = (contents.document.nodes[0]!.data as { src: string }).src;
    assert.ok(
      restored.startsWith("data:image/png;base64,"),
      `${size} bytes keep their media type`,
    );
    const payload = restored.slice(restored.indexOf(",") + 1);
    assert.equal(
      Buffer.from(payload, "base64").toString("hex"),
      Buffer.from(bytes).toString("hex"),
      `${size} bytes round trip unchanged`,
    );
  }
});

test("readZip decodes valid ZIP64 headers and rejects truncated ZIP64 archives", async () => {
  const name = new TextEncoder().encode("assets/clip.bin");
  const payload = new TextEncoder().encode("zip64-ok");
  const sum = crc32(payload);

  const local = new Uint8Array(30 + name.length);
  const lv = new DataView(local.buffer);
  lv.setUint32(0, 0x04034b50, true);
  lv.setUint16(4, 45, true);
  lv.setUint16(6, 0x0800, true);
  lv.setUint16(8, 0, true);
  lv.setUint32(14, sum, true);
  lv.setUint32(18, payload.length, true);
  lv.setUint32(22, payload.length, true);
  lv.setUint16(26, name.length, true);
  local.set(name, 30);

  const extra = new Uint8Array(20);
  const ev = new DataView(extra.buffer);
  ev.setUint16(0, 0x0001, true);
  ev.setUint16(2, 16, true);
  ev.setBigUint64(4, BigInt(payload.length), true);
  ev.setBigUint64(12, BigInt(payload.length), true);

  const central = new Uint8Array(46 + name.length + extra.length);
  const cv = new DataView(central.buffer);
  cv.setUint32(0, 0x02014b50, true);
  cv.setUint16(4, 45, true);
  cv.setUint16(6, 45, true);
  cv.setUint16(8, 0x0800, true);
  cv.setUint16(10, 0, true);
  cv.setUint32(16, sum, true);
  cv.setUint32(20, 0xffffffff, true);
  cv.setUint32(24, 0xffffffff, true);
  cv.setUint16(28, name.length, true);
  cv.setUint16(30, extra.length, true);
  cv.setUint32(42, 0, true);
  central.set(name, 46);
  central.set(extra, 46 + name.length);

  const cdOffset = local.length + payload.length;
  const eocd64Offset = cdOffset + central.length;
  const eocd64 = new Uint8Array(56);
  const e64v = new DataView(eocd64.buffer);
  e64v.setUint32(0, 0x06064b50, true);
  e64v.setBigUint64(4, 44n, true);
  e64v.setUint16(12, 45, true);
  e64v.setUint16(14, 45, true);
  e64v.setBigUint64(24, 1n, true);
  e64v.setBigUint64(32, 1n, true);
  e64v.setBigUint64(40, BigInt(central.length), true);
  e64v.setBigUint64(48, BigInt(cdOffset), true);

  const locator = new Uint8Array(20);
  const locv = new DataView(locator.buffer);
  locv.setUint32(0, 0x07064b50, true);
  locv.setBigUint64(8, BigInt(eocd64Offset), true);
  locv.setUint32(16, 1, true);

  const eocd = new Uint8Array(22);
  const eocdv = new DataView(eocd.buffer);
  eocdv.setUint32(0, 0x06054b50, true);
  eocdv.setUint16(8, 0xffff, true);
  eocdv.setUint16(10, 0xffff, true);
  eocdv.setUint32(12, 0xffffffff, true);
  eocdv.setUint32(16, 0xffffffff, true);

  const zipBytes = new Uint8Array(
    local.length + payload.length + central.length + eocd64.length + locator.length + eocd.length,
  );
  let pos = 0;
  for (const part of [local, payload, central, eocd64, locator, eocd]) {
    zipBytes.set(part, pos);
    pos += part.length;
  }

  const parsed = await readZip(zipBytes);
  assert.equal(new TextDecoder().decode(parsed.get("assets/clip.bin")), "zip64-ok");

  // Missing ZIP64 extra field in central directory is still rejected cleanly
  const bad = zipBytes.slice();
  const badView = new DataView(bad.buffer);
  badView.setUint16(cdOffset + 46 + name.length, 0x9999, true);
  await assert.rejects(readZip(bad));
});


test("Host imports keep generation evidence and redirect embedded Motion media to the target", async () => {
  const { createEmptyMotionWebDoc } = await import("../../../apps/web/src/features/motion/motionWebDoc.ts");
  const { CreationClient } = await import("../../../apps/web/src/backend/creationClient.ts");
  const { CreationProjection } = await import("../../../apps/web/src/backend/creationProjection.ts");
  const { readFileSync } = await import("node:fs");
  const snapshot = JSON.parse(readFileSync(new URL("../../fixtures/creation-project.json", import.meta.url), "utf8"));
  for (const key of ["canvasItems", "editorDocuments", "generationSpecs", "references", "jobs", "results"])
    snapshot[key] = [];
  const client = new CreationClient(snapshot.project.id);
  client.install(snapshot);
  const projection = new CreationProjection(client);
  projection.baseline = { ...createDocument(), id: client.id };
  projection.basis = snapshot;
  const src = "assets/hero.png";
  const doc = createDocument("Motion");
  const evidence = { source: "generated" as const, jobId: crypto.randomUUID(), inputFingerprint: "b".repeat(64) };
  const image = createNode("image", { x: 0, y: 0 }, {
    mediaRole: "generation", generationProvenance: evidence, title: "hero.png", src, mimeType: "image/png",
  });
  const motion = createNode("motion");
  motion.data.motion!.web = {
    ...createEmptyMotionWebDoc(), html: '<img src="assets/hero.png">',
    css: '.x{background:url(assets/hero.png)}', script: 'const img = "assets/hero.png"',
  };
  motion.data.prompt = "Example assets/hero.png";
  doc.nodes = [image];
  doc.hiddenNodes = [motion];
  const media: ArchiveMedia = { preparationId: crypto.randomUUID(), entries: new Map() };
  const manifest = {
    magic: "opendirector-canvas", formatVersion: 2,
    assets: [{ path: src, mimeType: "image/png", kind: "image" as const, provenance: evidence }],
  };
  const result = await restoreCanvasArchive(manifest, () => doc, media);
  assert.deepEqual(result.provenance.get(result.document.nodes[0]!.data.src!), evidence);
  assert.equal(result.document.hiddenNodes![0]!.data.prompt, motion.data.prompt);
  const v1 = await restoreCanvasArchive({ ...manifest, formatVersion: 1 }, () => doc, {
    preparationId: crypto.randomUUID(), entries: new Map(),
  });
  assert.equal(v1.provenance.size, 0);
  let registrations = 0;
  const assetId = crypto.randomUUID();
  client.importArchiveEntry = async (id, path, kind, _handle, importedFrom) => {
    registrations++;
    assert.equal(id, media.preparationId);
    assert.equal(path, src);
    assert.equal(importedFrom, "generated");
    return { assetId, kind, revision: 1, fingerprint: "sha256:" + "c".repeat(64) };
  };
  result.document.id = client.id;
  const { operations } = await projection.prepare(result.document, media);
  const editor = operations.find(op => op.type === "editor.create")!;
  assert.equal(editor.type, "editor.create");
  assert.equal(registrations, 1);
  assert.equal(JSON.stringify(editor).split("opendirector-asset://" + client.id + "/" + assetId).length, 4);
  assert.doesNotMatch(JSON.stringify(operations), /urn:uuid:|preparationId/);
});

test("Motion restores only media positions, including unquoted HTML and CSS URLs", async () => {
  const { createEmptyMotionWebDoc } = await import("../../../apps/web/src/features/motion/motionWebDoc.ts");
  const doc = createDocument("Motion");
  const motion = createNode("motion");
  const label = '<p title="assets/README.txt">"assets/noexample.png"</p>';
  motion.data.motion!.web = {
    ...createEmptyMotionWebDoc(),
    html: label + '<img src=assets/hero.png><video poster="assets/hero.png"></video>' +
      '<style>.a { background: url(assets/hero.png) }</style>' +
      '<div style="background:url(assets/hero.png#part)"></div>',
    css: '.hero { background: url("assets/hero.png") }',
    script: 'const img = "assets/hero.png"; const note = "assets/missing.txt";',
  };
  doc.nodes = [motion];
  for (const files of [
    new Map([["assets/hero.png", new Uint8Array([1])]]),
    { preparationId: crypto.randomUUID(), entries: new Map() },
  ]) {
    const { document, assets } = await restoreCanvasArchive({
      magic: "opendirector-canvas", formatVersion: 2,
      assets: [{ path: "assets/hero.png", kind: "image", mimeType: "image/png" }],
    }, () => structuredClone(doc), files);
    const web = document.nodes[0]!.data.motion!.web!;
    assert.equal(assets, 1);
    assert.ok(web.html.startsWith(label));
    assert.match(web.html, /#part/);
    assert.doesNotMatch(web.html + web.css + web.script, /assets\/hero/);
    assert.match(web.script!, /assets\/missing.txt/);
  }
});

test("text generation evidence is not a media filename", async () => {
  const doc = createDocument("Text");
  doc.nodes = [createNode("text", { x: 0, y: 0 }, {
    text: "Hello world", generationEvidence: { output: "Hello world", references: {} },
  })];
  const restored = await readCanvasArchive((await buildCanvasArchiveFixture(doc)).blob);
  assert.equal(restored.document.nodes[0]!.data.generationEvidence?.output, "Hello world");
});

test("timeline slots reject wrong inspected kinds and conflicting identities before projection", async () => {
  const { blob } = await buildCanvasArchiveFixture(textDocument());
  const entries = await readZip(blob);
  const json = (name: string) => JSON.parse(new TextDecoder().decode(entries.get(name)));
  for (const bad of ["image", "text", "file", "non-font", "identity"]) {
    const manifest = json("manifest.json");
    const doc = json("canvas.json");
    const timeline = doc.nodes[0].data.timeline;
    for (const item of manifest.assets) {
      const font = item.path === timeline.fonts[0].src;
      if (bad === "non-font" && font) {
        item.mimeType = "application/octet-stream";
        for (const view of timeline.fonts) view.mimeType = item.mimeType;
      }
      item.kind = font ? (bad === "image" || bad === "text" ? bad : "file") : bad === "file" ? "file" : "text";
    }
    if (bad === "identity") {
      timeline.fonts[1].asset = timeline.fonts[0].asset;
      timeline.fonts[1].src = "assets/another.otf";
      manifest.assets.push({ path: "assets/another.otf", mimeType: "font/otf", kind: "file" });
    }
    await assert.rejects(restoreCanvasArchive(manifest, () => doc, {
      preparationId: crypto.randomUUID(), entries: new Map(),
    }), /校验|冲突|integrity|conflicting/i);
  }
});

test("technical-looking prose survives inline export while staged media is blocked", async () => {
  const doc = createDocument("Literal examples");
  const text = "Example opendirector-import://p/i";
  const output = "opendirector-asset://p/i";
  doc.nodes = [createNode("text", { x: 0, y: 0 }, {
    text, prompt: "stream_token=example", generationEvidence: { output, references: {} },
  })];
  const { document } = await readCanvasArchive((await buildCanvasArchiveFixture(doc)).blob);
  assert.equal(document.nodes[0]!.data.text, text);
  assert.equal(document.nodes[0]!.data.prompt, "stream_token=example");
  assert.equal(document.nodes[0]!.data.generationEvidence?.output, output);
  doc.nodes.push(createNode("image", { x: 0, y: 0 }, { src: text }));
  await assert.rejects(buildCanvasArchiveFixture(doc));
});

test("Motion text can show a sample URI but cross-project API media must not survive export", async () => {
  const { createEmptyMotionWebDoc } = await import("../../../apps/web/src/features/motion/motionWebDoc.ts");
  const doc = createDocument("Motion");
  const motion = createNode("motion");
  const html = "<p>Example opendirector-import://p/i</p>";
  const web = { ...createEmptyMotionWebDoc(), html };
  motion.data.motion!.web = web;
  doc.nodes = [motion];
  const restored = await readCanvasArchive((await buildCanvasArchiveFixture(doc)).blob);
  assert.equal(restored.document.nodes[0]!.data.motion!.web!.html, html);
  web.html += '<img src="/api/creation/projects/other/assets/id/browser-image">';
  await assert.rejects(buildCanvasArchiveFixture(doc));
});

test("Motion srcset validates every candidate and restores archived ones", async () => {
  const { createEmptyMotionWebDoc } = await import("../../../apps/web/src/features/motion/motionWebDoc.ts");
  const doc = createDocument("Candidates");
  const motion = createNode("motion");
  const web = { ...createEmptyMotionWebDoc(), html: '<img srcset="hero.png 1x, opendirector-import://p/i 2x">' };
  motion.data.motion!.web = web;
  doc.nodes = [motion];
  await assert.rejects(buildCanvasArchiveFixture(doc));
  web.html = '<img srcset="assets/a.png 1x, assets/b.png 2x">';
  const restored = await restoreCanvasArchive({
    magic: "opendirector-canvas", formatVersion: 2,
    assets: ["assets/a.png", "assets/b.png"].map(path => ({path, kind: "image", mimeType: "image/png"})),
  }, () => structuredClone(doc), { preparationId: crypto.randomUUID(), entries: new Map() });
  assert.match(restored.document.nodes[0]!.data.motion!.web!.html, /urn:uuid:[^ ]+ 1x, urn:uuid:[^ ]+ 2x/);
});
