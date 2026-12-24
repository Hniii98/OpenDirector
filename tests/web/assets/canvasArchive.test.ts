import assert from "node:assert/strict";
import test from "node:test";
import { createHash } from "node:crypto";
import { buildCanvasArchive, planCanvasArchive, readCanvasArchive } from "../../../apps/web/src/features/library/canvasArchive.ts";
import { createDocument, createNode, type CanvasDocument } from "../../../apps/web/src/features/providers/model.ts";
import { crc32, createZip, readZip } from "../../../apps/web/src/features/library/zipArchive.ts";
import { readFileSync } from "node:fs";
import { assetReference, CreationClient, type CreationOperation } from "../../../apps/web/src/backend/creationClient.ts";
import { CreationProjection } from "../../../apps/web/src/backend/creationProjection.ts";
import { assembleNode } from "../../../apps/web/src/features/media-tools/editorAssembly.ts";
import { createCanvasToolTask } from "../../../apps/web/src/features/media-tools/toolCatalog.ts";
import type { ObjectVersion, ProjectSnapshot } from "../../../apps/web/src/contracts/generated.ts";
import { parseDocument, serializeDocument } from "../../../apps/web/src/features/canvas/storage.ts";
import { addTimelineClip } from "../../../apps/web/src/features/timeline/timeline.ts";

// Canvas Archive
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
const LONE_SURROGATE =
  /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;
const pngDataUrl = (bytes: Uint8Array) =>
  `data:image/png;base64,${Buffer.from(bytes).toString("base64")}`;
const dataUrlBytes = (url: string) =>
  new Uint8Array(Buffer.from(url.slice(url.indexOf(",") + 1), "base64"));

test("Canvas Archive — createDocument / createNode", async () => {
  // archive reads carry the original MIME type and propagate missing-original errors
  {
    const document = createDocument("HEIF");
    document.nodes = [createNode("image", undefined, { src: "blob:preview", mimeType: "image/heif" })];
    await assert.rejects(buildCanvasArchive(document, { read: async (src, mimeType) => {
      assert.equal(src, "blob:preview");
      assert.equal(mimeType, "image/heif");
      throw Error("original unavailable");
    } }), /original unavailable/);
  }
  // canvas archive separates media files from the document and names itself .canvas
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
  // identical media bytes are stored once even under different references
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
  // temporary object URLs are read once per source and never leave blob references behind
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
});

test("Canvas Archive — an unreadable asset aborts the export instead of writing an incomplete archive", async () => {
  // an unreadable asset aborts the export instead of writing an incomplete archive
  {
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
      buildCanvasArchive(document, {
        read: async () => {
          throw new Error("无法读取画布素材，未导出不完整的副本。");
        },
      }),
      /未导出不完整的副本/,
    );
  }
  // adopted generation outputs are exported as asset files too
  {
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
    const archive = await buildCanvasArchive(document, {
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
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 2);
    const restoredVideo = restored.document.nodes[0]!;
    assert.equal(restoredVideo.data.src, "data:video/mp4;base64,c291cmNl");
    assert.equal(
      restoredVideo.data.generationEvidence?.output,
      "data:video/mp4;base64,b3V0cHV0",
    );
  }
  // an exported archive imports back with its media, settings and edges
  {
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
    const archive = await buildCanvasArchive(document, {
      read: async (src) =>
        new Blob(
          [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
          { type: /^data:([^;]+)/.exec(src)![1] },
        ),
    });
    const contents = await readCanvasArchive(archive.blob);
    assert.equal(contents.assets, 2);
    assert.deepEqual(contents.document, document);
  }
  // a generation node keeps the provenance its picture was exported with
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
});

test("Canvas Archive — a version 1 archive still imports, without inventing provenance", async () => {
  // a version 1 archive still imports, without inventing provenance
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
  // import reports missing assets, foreign archives and newer formats
  {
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
    const archive = await buildCanvasArchive(document, {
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
  }
  // zip reading verifies checksums and rejects damaged entries
  {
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
  }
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

test("Canvas Archive — textDocument / buildCanvasArchive", async () => {
  // text canvas v3 preserves bytes, font slots and source identities while removing only restored foreign View refs
  {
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
      const archive = await buildCanvasArchive(document);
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
  }
  // canvas rejects unsupported text capabilities before document parsing and rejects unmarked text
  {
    const archive = await buildCanvasArchive(textDocument());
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
  }
  // canvas text resources must have bytes and fail on missing or damaged bundled files
  {
    const document = textDocument();
    delete document.nodes[0]!.data.timeline!.fonts![0]!.src;
    await assert.rejects(buildCanvasArchive(document), /字体|font/);
    const archive = await buildCanvasArchive(textDocument());
    const missing = await rebuildArchive(archive.blob, (files) => {
      files.delete(archive.assets[0]!);
    });
    await assert.rejects(readCanvasArchive(missing), /素材缺失|missing/);
    const damaged = await rebuildArchive(archive.blob, (files) => {
      files.set(archive.assets[0]!, new Uint8Array([9, 8, 7]));
    });
    await assert.rejects(readCanvasArchive(damaged), /校验|integrity/);
  }
});

test("Canvas Archive — readCanvasArchive / buildCanvasArchive", async () => {
  // restored same-byte logical sources register distinct target identities and reuse them on repeated projection
  {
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
    const restored = (
      await readCanvasArchive((await buildCanvasArchive(source)).blob)
    ).document;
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
    client.importBlob = async (blob, _name, kind) => {
      const id = `00000000-0000-0000-0000-${String(nextId++).padStart(12, "0")}`;
      const body = new Uint8Array(await blob.arrayBuffer());
      uploads.push({ id, body, kind });
      const fingerprint = `sha256:${createHash("sha256").update(body).digest("hex")}`;
      return { assetId: id, revision: 1, fingerprint, kind };
    };
    const first = await projection.prepare(restored);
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
    assert.doesNotMatch(JSON.stringify(timeline), /importIdentity|00000008760/);
    await projection.prepare(restored);
    assert.equal(
      uploads.length,
      4,
      "repeated save preparation reuses registered target refs",
    );
    const conflict = structuredClone(restored);
    conflict.nodes[0]!.data.timeline!.fonts![0]!.src =
      "data:font/otf;base64,CQgH";
    await assert.rejects(projection.prepare(conflict), /冲突|conflicting/);
    assert.equal(
      uploads.length,
      4,
      "conflicting immutable source input never registers another target",
    );
  }
  // imported media is byte-identical at every padding and chunk boundary
  {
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
      const archive = await buildCanvasArchive(document, {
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
  }
  // image nodes with long titles and surrogate pairs round trip with their media
  {
    const titles = [78, 79, 80].flatMap((count) =>
      ["🎬片场", "𠮷片场", "幕片场"].map(
        (suffix, suffixIndex) => ({
          title: `${"镜".repeat(count)}${suffix}`,
          bytes: Uint8Array.from([
            0x89,
            0x50,
            0x4e,
            0x47,
            count,
            suffixIndex,
          ]),
        }),
      ),
    );
    for (const { title, bytes } of titles) {
      const document = createDocument("长标题往返");
      document.nodes = [
        createNode(
          "image",
          { x: 0, y: 0 },
          { src: pngDataUrl(bytes), mimeType: "image/png", title },
        ),
      ];
      const archive = await buildCanvasArchive(document, {
        read: async () => new Blob([bytes as BlobPart], { type: "image/png" }),
      });
      assert.equal(archive.assets.length, 1);
      const assetName = archive.assets[0]!.slice("assets/".length);
      assert.doesNotMatch(assetName, LONE_SURROGATE, title);
      assert.ok([...assetName].length <= 80, `${title} stays within 80 code points`);
      const contents = await readCanvasArchive(archive.blob);
      const restored = contents.document.nodes[0]!;
      assert.equal(restored.data.title, title);
      assert.deepEqual(
        dataUrlBytes((restored.data as { src: string }).src),
        bytes,
        title,
      );
    }
  }
  // different media bytes stay distinct when long titles truncate to the same name
  {
    const prefix = "镜".repeat(79);
    const cases = [
      { title: `${prefix}🎬甲`, bytes: Uint8Array.from([1, 2, 3]) },
      { title: `${prefix}🎬乙`, bytes: Uint8Array.from([4, 5, 6]) },
    ];
    const document = createDocument("同名截断");
    document.nodes = cases.map(({ title, bytes }, index) =>
      createNode(
        "image",
        { x: index * 300, y: 0 },
        { src: pngDataUrl(bytes), mimeType: "image/png", title },
      ),
    );
    const archive = await buildCanvasArchive(document, {
      read: async (src) =>
        new Blob([dataUrlBytes(src) as BlobPart], { type: "image/png" }),
    });
    assert.equal(archive.assets.length, 2);
    assert.equal(new Set(archive.assets).size, 2);
    for (const path of archive.assets)
      assert.doesNotMatch(path, LONE_SURROGATE);
    const contents = await readCanvasArchive(archive.blob);
    for (const [index, expected] of cases.entries()) {
      const restored = contents.document.nodes[index]!;
      assert.equal(restored.data.title, expected.title);
      assert.deepEqual(
        dataUrlBytes((restored.data as { src: string }).src),
        expected.bytes,
        expected.title,
      );
    }
  }
  // media file names normalize lone surrogates into valid archive references
  {
    const cases = [
      { title: "前\ud83c后", path: "assets/前\uFFFD后.png" },
      { title: "前\udf3c后", path: "assets/前\uFFFD后.png" },
      {
        title: `${"镜".repeat(79)}\ud83c片场`,
        path: `assets/${"镜".repeat(79)}\uFFFD`,
      },
    ];
    for (const [index, expected] of cases.entries()) {
      const bytes = Uint8Array.from([7, index, 9]);
      const document = createDocument("孤立代理码元");
      document.nodes = [
        createNode(
          "image",
          { x: 0, y: 0 },
          {
            src: pngDataUrl(bytes),
            mimeType: "image/png",
            title: expected.title,
          },
        ),
      ];
      const archive = await buildCanvasArchive(document, {
        read: async () => new Blob([bytes as BlobPart], { type: "image/png" }),
      });
      assert.deepEqual(archive.assets, [expected.path]);
      assert.ok((await readZip(archive.blob)).has(expected.path));
      const contents = await readCanvasArchive(archive.blob);
      const restored = contents.document.nodes[0]!;
      assert.equal(restored.data.title, expected.title);
      assert.deepEqual(
        dataUrlBytes((restored.data as { src: string }).src),
        bytes,
      );
    }
  }
  // import still reports missing media for a long-title archive with a deleted asset
  {
    const title = `${"镜".repeat(79)}🎬片场`;
    const bytes = Uint8Array.from([0x89, 0x50, 0x4e, 0x47]);
    const document = createDocument("缺失校验");
    document.nodes = [
      createNode(
        "image",
        { x: 0, y: 0 },
        { src: pngDataUrl(bytes), mimeType: "image/png", title },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async () => new Blob([bytes as BlobPart], { type: "image/png" }),
    });
    const files = await readZip(archive.blob);
    files.delete(archive.assets[0]!);
    const rebuilt = await createZip(
      [...files].map(([path, data]) => ({ path, data })),
    );
    await assert.rejects(
      readCanvasArchive(rebuilt),
      /画布引用的素材缺失|missing/,
    );
  }
});

test("Canvas Archive — generated text evidence", async () => {
  {
    const body = "Fixture generated: 末班车刚刚离开。\n第二行\n\n第三行";
    const document = createDocument("生成文本");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "台词",
          text: body,
          mediaRole: "generation",
          generationEvidence: {
            output: body,
            references: {
              output: "sha256:reference-source",
              "ref-1": "sha256:source",
            },
          },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) => {
        assert.fail(`generated text body was read as media: ${src}`);
      },
    });
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 0);
    const node = restored.document.nodes[0]!;
    assert.equal(node.type, "text");
    assert.equal(node.data.text, body);
    assert.deepEqual(node.data.generationEvidence, {
      output: body,
      references: {
        output: "sha256:reference-source",
        "ref-1": "sha256:source",
      },
    });
  }

  {
    const originalText = "Original generated line";
    const originalUrl = "data:text/plain;base64,b3JpZ2luYWw=";
    const editedBody = "编辑后的正文\n第二行";
    const document = createDocument("编辑稿");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "文本记录",
          text: editedBody,
          mediaRole: "generation",
          generationEvidence: {
            output: originalText,
            references: { output: "sha256:source" },
          },
        },
      ),
      createNode(
        "text",
        { x: 320, y: 0 },
        {
          title: "媒体形状记录",
          text: editedBody,
          mediaRole: "generation",
          generationEvidence: { output: originalUrl, references: {} },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) => {
        assert.fail(`edited text archive read media: ${src}`);
      },
    });
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 0);
    const first = restored.document.nodes[0]!;
    assert.equal(first.data.text, editedBody);
    assert.equal(first.data.generationEvidence?.output, originalText);
    assert.deepEqual(first.data.generationEvidence?.references, {
      output: "sha256:source",
    });
    const second = restored.document.nodes[1]!;
    assert.equal(second.data.text, editedBody);
    assert.equal(second.data.generationEvidence?.output, originalUrl);
  }

  {
    const document = createDocument("隐藏文本标记");
    document.hiddenNodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "隐藏文本",
          text: "正文",
          mediaRole: "generation",
          generationEvidence: { output: "正文", references: {} },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document);
    const files = await readZip(archive.blob);
    const manifest = JSON.parse(
      new TextDecoder().decode(files.get("manifest.json")),
    );
    assert.equal(manifest.textEvidence, "literal");
  }

  {
    const editedBody = "编辑后的正文";
    const assetPath = "assets/图片.png";
    const imageData = "data:image/png;base64,aGVsbG8=";
    const read = async (src: string) =>
      new Blob(
        [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
        { type: "image/png" },
      );
    const document = createDocument("同名素材");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "台词",
          text: editedBody,
          mediaRole: "generation",
          generationEvidence: {
            output: assetPath,
            references: { output: "sha256:source" },
          },
        },
      ),
      createNode(
        "image",
        { x: 320, y: 0 },
        { title: "图片.png", src: imageData, mimeType: "image/png" },
      ),
    ];
    const archive = await buildCanvasArchive(document, { read });
    const files = await readZip(archive.blob);
    const manifest = JSON.parse(
      new TextDecoder().decode(files.get("manifest.json")),
    );
    assert.equal(manifest.textEvidence, "literal");
    assert.deepEqual(archive.assets, [assetPath]);

    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 1);
    assert.equal(restored.document.nodes[0]!.data.text, editedBody);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      assetPath,
    );
    assert.deepEqual(restored.document.nodes[0]!.data.generationEvidence?.references, {
      output: "sha256:source",
    });
    assert.equal(restored.document.nodes[1]!.data.src, imageData);

    const reexported = await buildCanvasArchive(restored.document, { read });
    const reread = await readCanvasArchive(reexported.blob);
    assert.equal(reread.assets, 1);
    assert.equal(reread.document.nodes[0]!.data.text, editedBody);
    assert.equal(
      reread.document.nodes[0]!.data.generationEvidence?.output,
      assetPath,
    );
    assert.equal(reread.document.nodes[1]!.data.src, imageData);
  }

  {
    const body = "assets/台词.txt";
    const document = createDocument("正文形似路径");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "正文",
          text: body,
          mediaRole: "generation",
          generationEvidence: { output: body, references: {} },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) => {
        assert.fail(`text body was read as media: ${src}`);
      },
    });
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 0);
    assert.equal(restored.document.nodes[0]!.data.text, body);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      body,
    );
  }

  {
    const visibleBody = "data:text/plain;base64,SGVsbG8=\n保留为正文";
    const hiddenBody = "opendirector-asset://project/asset\n不读取";
    const document = createDocument("文本形似媒体");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "可见文本",
          text: visibleBody,
          mediaRole: "generation",
          generationEvidence: { output: visibleBody, references: {} },
        },
      ),
    ];
    document.hiddenNodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "隐藏文本",
          text: hiddenBody,
          mediaRole: "generation",
          generationEvidence: { output: hiddenBody, references: {} },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) => {
        assert.fail(`text body was read as media: ${src}`);
      },
    });
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 0);
    assert.equal(restored.document.nodes[0]!.data.text, visibleBody);
    assert.equal(restored.document.hiddenNodes![0]!.data.text, hiddenBody);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      visibleBody,
    );
    assert.equal(
      restored.document.hiddenNodes![0]!.data.generationEvidence?.output,
      hiddenBody,
    );
  }

  {
    const generatedBody = "blob:https://example.com/generated\n正文";
    const manualBody = "blob:http://127.0.0.1:8000/manual";
    const document = createDocument("blob 正文");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "生成文本",
          text: generatedBody,
          mediaRole: "generation",
          generationEvidence: { output: generatedBody, references: {} },
        },
      ),
      createNode("text", { x: 320, y: 0 }, { title: "手动文本", text: manualBody }),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) => {
        assert.fail(`blob-shaped text body was read as media: ${src}`);
      },
    });
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 0);
    assert.equal(restored.document.nodes[0]!.data.text, generatedBody);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      generatedBody,
    );
    assert.equal(restored.document.nodes[1]!.data.text, manualBody);
  }

  {
    const document = createDocument("motion literal blob");
    const motion = createNode("motion", { x: 0, y: 0 });
    motion.data.motion!.web!.html = [
      "<div>blob: is a URL scheme</div>",
      '<div>Use "blob:https://example.com/x" carefully</div>',
      '<div>src="blob:https://example.com/display-only"</div>',
      '<img src="blob:https://example.com/display-only">',
      '<script>const s = "blob:";</script>',
      '<script>const scheme = "blob:https://";</script>',
      '<script>if (src.startsWith("blob:https://")) clear();</script>',
    ].join("\n");
    motion.data.motion!.web!.css =
      '/* blob: is a scheme; background: url(blob:null/display-only); content: "blob:https://example.com/x" */';
    motion.data.motion!.web!.script =
      'const scheme = "blob:https://"; const src = "blob:https://example.com/display-only"; if (src.startsWith("blob:https://")) clear();';
    document.nodes = [motion];
    const archive = await buildCanvasArchive(document);
    assert.deepEqual(archive.assets, []);
    const restored = await readCanvasArchive(archive.blob);
    const web = restored.document.nodes[0]!.data.motion!.web!;
    assert.match(web.html, /blob: is a URL scheme/);
    assert.match(web.html, /Use "blob:https:\/\/example\.com\/x" carefully/);
    assert.match(web.html, /src="blob:https:\/\/example\.com\/display-only"/);
    assert.match(web.html, /const s = "blob:";/);
    assert.match(web.html, /const scheme = "blob:https:\/\/";/);
    assert.match(web.html, /src\.startsWith\("blob:https:\/\/"\)/);
    assert.match(web.css, /url\(blob:null\/display-only\)/);
    assert.equal(web.script, motion.data.motion!.web!.script);
  }

  {
    const document = createDocument("nested blob");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "文本",
          text: "正文",
          mediaRole: "generation",
          generationEvidence: {
            output: "正文",
            references: { output: "blob:https://example.com/dangling" },
          },
        },
      ),
    ];
    await assert.rejects(
      buildCanvasArchive(document),
      /临时地址|transient/i,
    );
  }

  {
    const body = "末班车刚刚离开。\n下一站见。";
    const imageData = "data:image/png;base64,aGVsbG8=";
    const document = createDocument("文本与图片");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "生成台词",
          text: body,
          mediaRole: "generation",
          generationEvidence: { output: body, references: {} },
        },
      ),
      createNode(
        "image",
        { x: 320, y: 0 },
        {
          title: "参考图.png",
          src: imageData,
          mimeType: "image/png",
          generationEvidence: { output: imageData, references: {} },
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) =>
        new Blob(
          [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
          { type: /^data:([^;]+)/.exec(src)![1] },
        ),
    });
    assert.deepEqual(archive.assets, ["assets/参考图.png"]);
    const restored = await readCanvasArchive(archive.blob);
    assert.equal(restored.assets, 1);
    assert.equal(restored.document.nodes[0]!.data.text, body);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      body,
    );
    const restoredImage = restored.document.nodes[1]!;
    assert.equal(restoredImage.data.src, imageData);
    assert.equal(restoredImage.data.generationEvidence?.output, imageData);
  }

  {
    const body = "生成正文\n第二行";
    const imageData = "data:image/png;base64,aGVsbG8=";
    const document = createDocument("缺失媒体");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "文本",
          text: body,
          mediaRole: "generation",
          generationEvidence: { output: body, references: {} },
        },
      ),
      createNode(
        "image",
        { x: 320, y: 0 },
        {
          title: "图片.png",
          src: imageData,
          mimeType: "image/png",
        },
      ),
    ];
    const archive = await buildCanvasArchive(document, {
      read: async (src) =>
        new Blob(
          [Uint8Array.from(atob(src.split(",")[1]!), (c) => c.charCodeAt(0))],
          { type: "image/png" },
        ),
    });
    const files = await readZip(archive.blob);
    files.delete(archive.assets[0]!);
    const manifest = JSON.parse(
      new TextDecoder().decode(files.get("manifest.json")),
    );
    manifest.assets = manifest.assets.filter(
      (asset: { path: string }) => asset.path !== archive.assets[0],
    );
    files.set("manifest.json", new TextEncoder().encode(JSON.stringify(manifest)));
    const broken = await createZip([...files].map(([path, data]) => ({ path, data })));
    await assert.rejects(
      readCanvasArchive(broken),
      /素材缺失：assets\/图片\.png/,
    );
  }
});

test("Canvas Archive — legacy text evidence migration", async () => {
  {
    const body = "data:text/plain;base64,SGVsbG8=";
    const assetPath = "assets/台词.txt";
    const bytes = new TextEncoder().encode("Hello");
    const provenance = {
      source: "generated" as const,
      jobId: "6f1d1f3e-0000-4000-8000-000000000000",
      inputFingerprint: "a".repeat(64),
    };
    const document = createDocument("旧归档生成文本");
    const node = createNode(
      "text",
      { x: 0, y: 0 },
      {
        title: "台词",
        text: body,
        mediaRole: "generation",
        generationProvenance: provenance,
        generationEvidence: {
          output: assetPath,
          references: {
            output: "sha256:reference-source",
            "ref-1": "sha256:source",
          },
        },
      },
    );
    document.nodes = [node];
    const manifest = {
      magic: "opendirector-canvas",
      formatVersion: 2,
      name: document.title,
      exportedAt: "2026-11-02T01:30:18.000Z",
      document: "canvas.json",
      assets: [
        {
          path: assetPath,
          mimeType: "text/plain",
          byteSize: bytes.length,
          sha256: createHash("sha256").update(bytes).digest("hex"),
          provenance,
        },
      ],
    };
    const archive = await createZip([
      {
        path: "manifest.json",
        data: new TextEncoder().encode(JSON.stringify(manifest)),
        compress: true,
      },
      {
        path: "canvas.json",
        data: new TextEncoder().encode(JSON.stringify(document)),
        compress: true,
      },
      { path: assetPath, data: bytes },
    ]);
    const contents = await readCanvasArchive(archive);
    assert.equal(contents.assets, 1);
    const restored = contents.document.nodes[0]!;
    assert.equal(restored.data.text, body);
    assert.equal(restored.data.generationEvidence?.output, body);
    assert.deepEqual(restored.data.generationEvidence?.references, {
      output: "sha256:reference-source",
      "ref-1": "sha256:source",
    });
    assert.deepEqual(contents.provenance.get(body), provenance);
  }

  {
    const assetPath = "assets/earlier.txt";
    const bytes = new TextEncoder().encode("Hello");
    const document = createDocument("旧归档空正文");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "空台词",
          text: "",
          mediaRole: "generation",
          generationEvidence: { output: assetPath, references: {} },
        },
      ),
    ];
    const manifest = {
      magic: "opendirector-canvas",
      formatVersion: 2,
      name: document.title,
      exportedAt: "2026-11-02T01:30:18.000Z",
      document: "canvas.json",
      assets: [
        {
          path: assetPath,
          mimeType: "text/plain",
          byteSize: bytes.length,
          sha256: createHash("sha256").update(bytes).digest("hex"),
        },
      ],
    };
    const archive = await createZip([
      {
        path: "manifest.json",
        data: new TextEncoder().encode(JSON.stringify(manifest)),
        compress: true,
      },
      {
        path: "canvas.json",
        data: new TextEncoder().encode(JSON.stringify(document)),
        compress: true,
      },
      { path: assetPath, data: bytes },
    ]);
    const restored = await readCanvasArchive(archive);
    const recoveredUrl = "data:text/plain;base64,SGVsbG8=";
    assert.equal(restored.assets, 1);
    const node = restored.document.nodes[0]!;
    assert.equal(node.data.text, "");
    assert.equal(node.data.generationEvidence?.output, recoveredUrl);

    const reexported = await buildCanvasArchive(restored.document);
    const reread = await readCanvasArchive(reexported.blob);
    const nodeAgain = reread.document.nodes[0]!;
    assert.equal(nodeAgain.data.text, "");
    assert.equal(nodeAgain.data.generationEvidence?.output, recoveredUrl);
  }

  {
    const editedBody = "编辑后的正文";
    const assetPath = "assets/图片.png";
    const imageData = "data:image/png;base64,aGVsbG8=";
    const bytes = new TextEncoder().encode("hello");
    const document = createDocument("旧合同名素材");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "台词",
          text: editedBody,
          mediaRole: "generation",
          generationEvidence: {
            output: assetPath,
            references: { output: "sha256:source" },
          },
        },
      ),
      createNode(
        "image",
        { x: 320, y: 0 },
        { title: "图片.png", src: assetPath, mimeType: "image/png" },
      ),
    ];
    const manifest = {
      magic: "opendirector-canvas",
      formatVersion: 3,
      requiredCapabilities: ["timeline.text.v1"],
      name: document.title,
      exportedAt: "2026-11-02T01:30:18.000Z",
      document: "canvas.json",
      assets: [
        {
          path: assetPath,
          mimeType: "image/png",
          byteSize: bytes.length,
          sha256: createHash("sha256").update(bytes).digest("hex"),
        },
      ],
    };
    const archive = await createZip([
      {
        path: "manifest.json",
        data: new TextEncoder().encode(JSON.stringify(manifest)),
        compress: true,
      },
      {
        path: "canvas.json",
        data: new TextEncoder().encode(JSON.stringify(document)),
        compress: true,
      },
      { path: assetPath, data: bytes },
    ]);
    const restored = await readCanvasArchive(archive);
    assert.equal(restored.assets, 1);
    assert.equal(restored.document.nodes[0]!.data.text, editedBody);
    assert.equal(
      restored.document.nodes[0]!.data.generationEvidence?.output,
      imageData,
    );
    assert.deepEqual(restored.document.nodes[0]!.data.generationEvidence?.references, {
      output: "sha256:source",
    });
    assert.equal(restored.document.nodes[1]!.data.src, imageData);
  }

  {
    const original = "Original generated";
    const originalUrl = `data:text/plain;base64,${Buffer.from(original).toString("base64")}`;
    const editedBody = "编辑后的正文\n第二行";
    const assetPath = "assets/original.txt";
    const bytes = new TextEncoder().encode(original);
    const document = createDocument("旧归档编辑稿");
    document.nodes = [
      createNode(
        "text",
        { x: 0, y: 0 },
        {
          title: "编辑台词",
          text: editedBody,
          mediaRole: "generation",
          generationEvidence: {
            output: assetPath,
            references: { output: "sha256:source" },
          },
        },
      ),
    ];
    const manifest = {
      magic: "opendirector-canvas",
      formatVersion: 2,
      name: document.title,
      exportedAt: "2026-11-02T01:30:18.000Z",
      document: "canvas.json",
      assets: [
        {
          path: assetPath,
          mimeType: "text/plain",
          byteSize: bytes.length,
          sha256: createHash("sha256").update(bytes).digest("hex"),
        },
      ],
    };
    const archive = await createZip([
      {
        path: "manifest.json",
        data: new TextEncoder().encode(JSON.stringify(manifest)),
        compress: true,
      },
      {
        path: "canvas.json",
        data: new TextEncoder().encode(JSON.stringify(document)),
        compress: true,
      },
      { path: assetPath, data: bytes },
    ]);
    const contents = await readCanvasArchive(archive);
    assert.equal(contents.assets, 1);
    const restored = contents.document.nodes[0]!;
    assert.equal(restored.data.text, editedBody);
    assert.equal(restored.data.generationEvidence?.output, originalUrl);
    assert.deepEqual(restored.data.generationEvidence?.references, {
      output: "sha256:source",
    });

    const reexported = await buildCanvasArchive(contents.document);
    const reread = await readCanvasArchive(reexported.blob);
    const nodeAgain = reread.document.nodes[0]!;
    assert.equal(nodeAgain.data.text, editedBody);
    assert.equal(nodeAgain.data.generationEvidence?.output, originalUrl);
  }
});


// Archive Generation Import
/** An empty project that an archive is about to be imported into. */
function emptyProject() {
  const source = JSON.parse(
    readFileSync(
      new URL("../../fixtures/creation-project.json", import.meta.url),
      "utf8",
    ),
  ) as ProjectSnapshot;
  const snapshot: ProjectSnapshot = {
    ...source,
    canvasItems: [],
    generationSpecs: [],
    references: [],
    editorDocuments: [],
    jobs: [],
    results: [],
  };
  const client = new CreationClient(snapshot.project.id);
  client.install(snapshot);
  client.mediaUrl = async (id) => `blob:${id}`;
  client.view = async () => ({
    projectId: client.id,
    clientId: crypto.randomUUID(),
    viewport: { x: 0, y: 0, zoom: 1 },
    selectedItemIds: [],
    activeEditorId: null,
    playheads: [],
    generationCounts: {},
  });
  const batches: {
    operations: CreationOperation[];
    versions: readonly ObjectVersion[];
  }[] = [];
  client.batch = async (operations, versions) => {
    batches.push({ operations, versions });
    return undefined;
  };
  // Uploads are an HTTP round trip; the projection only needs a reference back.
  const uploaded: { name: string; importedFrom?: string }[] = [];
  client.importBlob = async (
    _blob,
    name,
    _kind,
    _handle,
    importedFrom?: "generated" | "edited",
  ) => {
    uploaded.push({ name, importedFrom });
    const asset = source.assets[0]!;
    return {
      assetId: asset.id,
      revision: asset.revision,
      fingerprint: asset.fingerprint,
      kind: asset.kind,
    };
  };
  return { client, batches, snapshot, uploaded };
}

function archiveDocument(
  mediaRole: "asset" | "generation",
  projectId: string,
) {
  const document: CanvasDocument = createDocument("导入");
  document.id = projectId;
  document.nodes = [
    createNode(
      "image",
      { x: 0, y: 0 },
      {
        src: "data:image/png;base64,aGVsbG8=",
        mimeType: "image/png",
        title: "图片生成.png",
        mediaRole,
        ...(mediaRole === "generation"
          ? {
              generationProvenance: {
                source: "generated" as const,
                jobId: "6f1d1f3e-0000-4000-8000-000000000000",
                inputFingerprint: "a".repeat(64),
              },
            }
          : {}),
      },
    ),
  ];
  return document;
}

for (const withProvenance of [true, false]) {
  test(`an imported generation node is shown as a generation item (provenance: ${withProvenance})`, async () => {
    const { client, batches, snapshot, uploaded } = emptyProject();
    const projection = new CreationProjection(client);
    const baseline = await projection.read();
    projection.baseline = baseline;
    projection.basis = snapshot;
    const document = archiveDocument("generation", client.id);
    if (!withProvenance) delete document.nodes[0]!.data.generationProvenance;
    await projection.save(document);

    const operations = batches[0]!.operations;
    const show = operations.find(
      (op) => op.type === "canvas.show",
    ) as Extract<CreationOperation, { type: "canvas.show" }>;
    assert.ok(show, "the node is shown");
    const binding = show.payload.item.binding;
    assert.ok(binding, "the item carries a binding");

    if (withProvenance) {
      // The show itself must carry the generation binding: converting a
      // material item afterwards is refused by the backend.
      assert.equal(binding.role, "generation");
      assert.ok("materialOverride" in binding);
      assert.ok(
        !operations.some((op) => op.type === "canvas.configure"),
        "no late upgrade attempt",
      );
      const spec = operations.findIndex(
        (op) => op.type === "generationSpec.create",
      );
      const shown = operations.indexOf(show);
      assert.ok(spec >= 0 && spec < shown, "the spec exists before the show");
      assert.equal(uploaded[0]?.importedFrom, "generated");
    } else {
      // A v1 archive has no evidence, so the node stays a plain material.
      assert.equal(binding.role, "material");
      assert.equal(uploaded[0]?.importedFrom, undefined);
    }
    assert.ok(
      !operations.some((op) => op.type === "canvas.materialize"),
      "a new node is never materialized",
    );
  });
}

async function importArchive(document: CanvasDocument) {
  const { client, batches, snapshot } = emptyProject();
  const uploaded: { name: string; kind: string; importedFrom?: string }[] = [];
  client.importBlob = async (_blob, name, kind, _handle, importedFrom) => {
    uploaded.push({ name, kind, importedFrom });
    const template = snapshot.assets.find((entry) => entry.kind === kind)!;
    const asset: ProjectSnapshot["assets"][number] = {
      ...template,
      id: crypto.randomUUID(),
      name,
      provenance: {
        ...template.provenance,
        source: importedFrom ? "imported" : "upload",
        importedFrom: importedFrom ?? null,
      },
    };
    client.install({ ...client.snapshot, assets: [...client.snapshot.assets, asset] });
    return assetReference(asset);
  };
  const projection = new CreationProjection(client);
  projection.baseline = await projection.read();
  projection.basis = snapshot;
  document.id = client.id;
  const archive = await buildCanvasArchive(document);
  await projection.save((await readCanvasArchive(archive.blob)).document);
  return { uploaded, operations: batches[0]!.operations, assets: client.snapshot.assets };
}

for (const hidden of ["generation", "asset"] as const) {
  test(`identical archived images retain their own sources (hidden: ${hidden})`, async () => {
    const document = archiveDocument("generation", crypto.randomUUID());
    const generated = document.nodes[0]!;
    const plain = archiveDocument("asset", document.id).nodes[0]!;
    const subject = assembleNode(generated, createNode("subject", { x: 500, y: 0 }));
    document.nodes = [hidden === "generation" ? plain : generated, subject.node];
    document.hiddenNodes = [hidden === "generation" ? generated : plain];
    document.edges = [{
      id: crypto.randomUUID(), source: generated.id, target: subject.node.id,
      intent: "assembly_input", assemblySlotId: subject.slotId,
    }];

    const { uploaded, operations, assets } = await importArchive(document);
    assert.equal(uploaded.length, 2);
    const items = operations.filter((op) => op.type === "canvas.show").map((op) => op.payload.item);
    const output = items.find((item) => item.id === generated.id)?.binding;
    const input = items.find((item) => item.id === plain.id)?.binding;
    assert.ok(output?.role === "generation" && output.materialOverride);
    assert.ok(input?.role === "material");
    assert.equal(assets.find((asset) => asset.id === output.materialOverride?.assetId)?.provenance.importedFrom, "generated");
    assert.equal(assets.find((asset) => asset.id === input.objectRef.assetId)?.provenance.source, "upload");
    const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
    assert.ok(editor?.kind === "subject");
    assert.deepEqual(editor.data.main, output.materialOverride);
    assert.deepEqual(editor.inputConnections?.[0]?.asset, output.materialOverride);
  });
}

for (const copy of ["none", "before", "after"] as const) {
  test(`an archived dubbing draft and unlinked timeline share the dubbed video (plain copy: ${copy})`, async () => {
    const document = createDocument("Dubbing");
    const video = { src: "data:video/mp4;base64,aGVsbG8=", mimeType: "video/mp4" };
    const assetId = crypto.randomUUID();
    const dubbed = createNode("audio", { x: 0, y: 0 }, {
      ...video,
      backendAssetId: assetId,
      title: "Dubbing.wav",
      mediaRole: "generation",
      generationProvenance: { source: "generated" },
      settings: { ...document.settings, mode: "audio", audioTask: "dubbing", targetLanguage: "en" },
    });
    const tool = copy === "none" ? "audio-transcribe" : "audio-separation";
    dubbed.data.taskDraft = createCanvasToolTask(
      tool, [dubbed.id], tool === "audio-separation" ? { mode: "voice" } : {},
    );
    document.nodes = [dubbed];
    if (copy !== "none") {
      const clip = createNode("video", { x: 450, y: 0 }, {
        ...video, backendAssetId: crypto.randomUUID(), title: "Clip.mp4", mediaRole: "asset",
      });
      document.nodes = copy === "before" ? [clip, dubbed] : [dubbed, clip];
    }
    const timeline = createNode("timeline", { x: 900, y: 0 });
    timeline.data.timeline = addTimelineClip(timeline.data.timeline!, {
      ...video, id: crypto.randomUUID(), assetId, title: "Dubbing.mp4", kind: "video", durationSeconds: 5,
    });
    document.nodes.unshift(timeline);
    const { uploaded, operations } = await importArchive(document);
    assert.equal(uploaded.length, copy === "none" ? 1 : 2);
    assert.deepEqual(uploaded.find((entry) => entry.importedFrom), {
      name: "Dubbing.mp4", kind: "video", importedFrom: "generated",
    });
    const show = operations.find(
      (op) => op.type === "canvas.show" && op.payload.item.kind === "audio",
    );
    assert.ok(show && show.type === "canvas.show");
    const item = show.payload.item;
    assert.equal(item.kind, "audio");
    assert.equal(item.binding.role, "generation");
    assert.equal(item.binding.materialOverride?.kind, "video");
    const editors = operations.filter((op) => op.type === "editor.create").map((op) => op.payload.document);
    const sequence = editors.find((doc) => doc.kind === "timeline");
    assert.ok(sequence);
    assert.deepEqual(sequence.inputConnections, []);
    assert.deepEqual(sequence.data.importedAssets?.[0]?.asset, item.binding.materialOverride);
    const clip = sequence.data.tracks.flatMap((track) => track.clips)[0]!;
    assert.deepEqual(clip.resource.asset, item.binding.materialOverride);
    const editor = editors.find((doc) => doc.kind === "media_edit");
    assert.ok(editor?.kind === "media_edit");
    assert.equal(editor.data.tool, tool);
    assert.deepEqual(editor.data.parameters, dubbed.data.taskDraft.parameters);
    assert.deepEqual(editor.data.sourceItems, [item.id]);
    assert.deepEqual(editor.data.sources, [item.binding.materialOverride]);
    if (copy === "none") return;
    assert.deepEqual(uploaded.find((entry) => !entry.importedFrom), {
      name: "Clip.mp4", kind: "video", importedFrom: undefined,
    });
    const plain = operations.find((op) => op.type === "canvas.show" && op.payload.item.kind === "video");
    assert.ok(plain?.type === "canvas.show" && plain.payload.item.binding?.role === "material");
    assert.notEqual(plain.payload.item.binding.objectRef.assetId, item.binding.materialOverride?.assetId);
  });
}

for (const shared of [true, false]) {
  test(`an archived timeline preserves dubbed video identities (shared: ${shared})`, async () => {
    const document = createDocument("Dubbing");
    const video = {
      src: "data:video/mp4;base64,aGVsbG8=", mimeType: "video/mp4",
      generationProvenance: { source: "generated" as const },
    };
    const dub = (title: string) => createNode("audio", { x: 0, y: 0 }, {
      ...video, title, backendAssetId: crypto.randomUUID(), mediaRole: "generation",
      settings: { ...document.settings, mode: "audio", audioTask: "dubbing", targetLanguage: "en" },
    });
    const first = dub("A");
    const second = shared
      ? createNode("video", { x: 450, y: 0 }, {
          ...video, title: "Copy", backendAssetId: first.data.backendAssetId, mediaRole: "asset",
        })
      : dub("B");
    if (!shared) second.data.src = "data:video/mp4,hello";
    const timeline = createNode("timeline", { x: 900, y: 0 });
    for (const { data } of [first, second]) {
      timeline.data.timeline = addTimelineClip(timeline.data.timeline!, {
        id: data.backendAssetId!, assetId: data.backendAssetId, title: data.title,
        src: data.src, mimeType: video.mimeType, kind: "video", durationSeconds: 5,
      });
    }
    for (const order of [[first, second], [second, first]]) {
      document.nodes = [timeline, ...order];
      const { uploaded, operations } = await importArchive(document);
      assert.equal(uploaded.length, shared ? 1 : 2);
      const items = operations.filter((op) => op.type === "canvas.show").map((op) => op.payload.item);
      const assets = [first, second].map((node) => {
        const binding = items.find((item) => item.id === node.id)?.binding;
        assert.ok(binding?.role === "generation" || binding?.role === "material");
        return binding.role === "material" ? binding.objectRef : binding.materialOverride!;
      });
      assert.equal(assets[0]!.assetId === assets[1]!.assetId, shared);
      const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
      assert.ok(editor?.kind === "timeline");
      assert.deepEqual(editor.data.importedAssets?.map((entry) => entry.asset), shared ? assets.slice(0, 1) : assets);
      const clips = editor.data.tracks.flatMap((track) => track.clips ?? []);
      assert.deepEqual(clips.map((clip) => clip.resource.asset), assets);
    }
  });
}

for (const kind of ["timeline", "motion", "subject"] as const) {
  for (const state of ["unlinked", "replaced", "detached"] as const) {
    test(`an archived ${kind} preserves its original video when ${state}`, async () => {
      const document = createDocument("Dubbing");
      const video = {
        backendAssetId: crypto.randomUUID(), src: "data:video/mp4;base64,AAAA",
        mimeType: "video/mp4", media: { durationSeconds: 5 },
      };
      const original = createNode("video", { x: 0, y: 0 }, {
        ...video, mediaRole: "asset", generationProvenance: { source: "generated" },
      });
      const source = createNode("video", { x: 400, y: 0 }, { ...video, mediaRole: "asset" });
      const { node, slotId } = assembleNode(source, createNode(kind, { x: 800, y: 0 }));
      if (state !== "unlinked") {
        document.edges = [{
          id: crypto.randomUUID(), source: source.id, target: node.id,
          intent: "assembly_input", assemblySlotId: slotId,
        }];
      }
      source.data.backendAssetId = crypto.randomUUID();
      document.nodes = state === "detached" ? [node, source] : [node, source, original];
      const { uploaded, operations } = await importArchive(document);
      const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
      assert.ok(editor && editor.kind === kind);
      assert.deepEqual(editor.inputConnections, []);
      assert.equal(uploaded.length, 2);
      const asset = editor.kind === "timeline"
        ? editor.data.tracks.flatMap((track) => track.clips ?? [])[0]?.resource.asset
        : editor.kind === "motion" ? editor.data.inputs?.[0]?.asset : editor.data.main;
      assert.ok(asset);
      for (const op of operations) {
        if (op.type !== "canvas.show" || op.payload.item.binding?.role !== "material") continue;
        assert.equal(op.payload.item.binding.objectRef.assetId === asset.assetId, op.payload.item.id === original.id);
      }
    });
  }
}

test("an unlinked timeline keeps its own asset when the same ID carries different bytes", async () => {
  const { document, source } = assembledTimeline(crypto.randomUUID(), crypto.randomUUID());
  document.edges = [];
  source.data.src = "data:video/mp4;base64,AQID";
  const { uploaded, operations } = await importArchive(document);
  assert.equal(uploaded.length, 2);
  const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
  const show = operations.find((op) => op.type === "canvas.show" && op.payload.item.kind === "video");
  assert.ok(editor?.kind === "timeline");
  assert.ok(show?.type === "canvas.show" && show.payload.item.binding?.role === "material");
  const clip = editor.data.tracks.flatMap((track) => track.clips)[0]!;
  assert.notEqual(clip.resource.asset.assetId, show.payload.item.binding.objectRef.assetId);
  assert.deepEqual(editor.data.importedAssets?.[0]?.asset, clip.resource.asset);
});

test("an archived timeline shares the generated clip with its source", async () => {
  const { document, source } = assembledTimeline(crypto.randomUUID());
  source.data.mediaRole = "generation";
  source.data.generationProvenance = { source: "generated" };
  const { uploaded, operations } = await importArchive(document);
  assert.equal(uploaded.length, 1);
  const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
  assert.ok(editor?.kind === "timeline");
  const clip = editor.data.tracks.flatMap((track) => track.clips)[0]!;
  assert.deepEqual(clip.resource.asset, editor.inputConnections?.[0]?.asset);
  assert.deepEqual(editor.data.importedAssets?.[0]?.asset, clip.resource.asset);
});

test("an archived smart edit keeps its generated image as the source", async () => {
  const document = archiveDocument("generation", crypto.randomUUID());
  const image = document.nodes[0]!;
  image.data.taskDraft = {
    version: 1,
    tool: "smart-edit",
    sourceNodeIds: [image.id],
    parameters: { prompt: "edit next" },
  };
  const { uploaded, operations } = await importArchive(document);
  assert.equal(uploaded.length, 1);
  const show = operations.find((op) => op.type === "canvas.show");
  const editor = operations.find((op) => op.type === "editor.create")?.payload.document;
  assert.ok(show?.payload.item.binding?.role === "generation" && editor?.kind === "media_edit");
  assert.deepEqual(editor.data.sources, [show.payload.item.binding.materialOverride]);
});

test("an imported group is created before the members that name it", async () => {
  // Documents list nodes in visual order, so a group can come after its own
  // members. A batch applies in sequence: the member would then name a parent
  // that does not exist yet and the whole import would be refused.
  const { client, batches, snapshot } = emptyProject();
  const projection = new CreationProjection(client);
  projection.baseline = await projection.read();
  projection.basis = snapshot;
  const projectId = client.id;
  const document: CanvasDocument = createDocument("分组顺序");
  document.id = projectId;
  const group = createNode("group", { x: 0, y: 0 }, { title: "图片生成" });
  const child = createNode(
    "image",
    { x: 10, y: 10 },
    {
      src: "data:image/png;base64,aGVsbG8=",
      mimeType: "image/png",
      title: "图片生成预览",
      mediaRole: "asset",
    },
  );
  child.parentId = group.id;
  // Deliberately the wrong order: the member is listed first.
  document.nodes = [child, group];

  await projection.save(document);
  const operations = batches[0]!.operations;

  const shown = operations
    .map((op, index) => ({ op, index }))
    .filter(
      (entry) =>
        entry.op.type === "canvas.show" &&
        (entry.op.payload.item.id === child.id ||
          entry.op.payload.item.id === group.id),
    );
  const groupIndex = operations.findIndex(
    (op) => op.type === "canvas.show" && op.payload.item.id === group.id,
  );
  const childIndex = operations.findIndex(
    (op) => op.type === "canvas.show" && op.payload.item.id === child.id,
  );
  assert.equal(shown.length, 2, "both nodes are shown");
  assert.ok(groupIndex >= 0, "the group is created");
  assert.ok(childIndex >= 0, "the member is created");
  assert.ok(
    groupIndex < childIndex,
    "the group exists before the member that names it",
  );
});

/** A timeline whose single clip was assembled from `source`. */
function assembledTimeline(projectId: string, backendAssetId?: string) {
  const document: CanvasDocument = createDocument("装配");
  document.id = projectId;
  const source = createNode("video", { x: 0, y: 0 }, {
    backendAssetId,
    src: "data:video/mp4;base64,AAAA",
    mimeType: "video/mp4",
    media: { durationSeconds: 5 },
  });
  const timeline = createNode("timeline", { x: 200, y: 0 });
  const assembled = assembleNode(source, timeline).node;
  document.nodes = [source, assembled];
  document.edges = [
    {
      id: crypto.randomUUID(),
      source: source.id,
      target: assembled.id,
      intent: "assembly_input",
      assemblySlotId: assembled.data.timeline!.tracks
        .flatMap((track) => track.clips)[0]!.id,
    },
  ];
  return { document, source, timeline: assembled };
}

test("Archive Generation Import — emptyProject / assembledTimeline", async () => {
  // a clip still carrying the media it was assembled with keeps its link
  {
    const { client, batches, snapshot } = emptyProject();
    const projection = new CreationProjection(client);
    projection.baseline = await projection.read();
    projection.basis = snapshot;
    const { document } = assembledTimeline(client.id);
    await projection.save(document);

    const created = batches[0]!.operations.find(
      (op) => op.type === "editor.create",
    ) as Extract<CreationOperation, { type: "editor.create" }>;
    assert.equal(created.payload.document.inputConnections?.length, 1);
  }
  // a link the project already recorded survives its source being regenerated
  {
    // The export/import pair is not the only path that produces a clip whose
    // source moved on: regenerating a node does it in place. Such a link is
    // already recorded, and the backend retains it, so the projection must keep
    // it instead of dropping it as if it were a fresh lie.
    const base = emptyProject();
    const { client, batches } = base;
    const { document, source, timeline } = assembledTimeline(client.id);
    const edge = document.edges[0]!;
    const asset = base.snapshot.assets[0]!;
    const editorId = crypto.randomUUID();
    const snapshot: ProjectSnapshot = {
      ...base.snapshot,
      canvasItems: [
        {
          id: timeline.id,
          projectId: client.id,
          revision: 1,
          kind: "timeline",
          title: "时间线 1",
          position: { x: 0, y: 0 },
          width: 720,
          height: 280,
          zIndex: 0,
          locked: false,
          visible: true,
          parentId: null,
          tags: [],
          binding: {
            role: "editor",
            objectRef: { objectType: "editor_document", id: editorId, kind: "timeline" },
          },
        },
      ],
      editorDocuments: [
        {
          id: editorId,
          projectId: client.id,
          revision: 1,
          schemaVersion: 1,
          kind: "timeline",
          inputConnections: [
            {
              id: edge.id,
              sourceId: source.id,
              slotId: edge.assemblySlotId!,
              asset: {
                assetId: asset.id,
                revision: asset.revision,
                fingerprint: asset.fingerprint,
                kind: asset.kind,
              },
            },
          ],
          data: { fps: 24, width: 64, height: 64, importedAssets: [], tracks: [] },
        },
      ],
    };
    client.install(snapshot);
    const projection = new CreationProjection(client);
    projection.baseline = await projection.read();
    projection.basis = snapshot;

    source.data.src = "data:video/mp4;base64,BBBB";
    // Any real edit is enough to make the document worth saving.
    timeline.data.timeline!.tracks[0]!.clips[0]!.outPoint = 4.5;
    await projection.save(document);

    const saved = batches[0]!.operations.find(
      (op) => op.type === "editor.save",
    ) as Extract<CreationOperation, { type: "editor.save" }> | undefined;
    assert.ok(saved, "the trimmed timeline is saved");
    assert.equal(
      saved.payload.document.inputConnections?.length,
      1,
      "the recorded link is retained",
    );
  }
  // an archive whose clip outlived a regenerated source imports without the stale link
  {
    // Regenerating a source node leaves the assembled clip holding the media it
    // was assembled with, so an exported archive can pair a clip with a node that
    // no longer produces it. The clip is still valid on its own; the link is what
    // the backend refuses, because a fresh connection must name the source's
    // current media.
    const { client, batches, snapshot } = emptyProject();
    const projection = new CreationProjection(client);
    projection.baseline = await projection.read();
    projection.basis = snapshot;
    const { document, source } = assembledTimeline(client.id);
    source.data.src = "data:video/mp4;base64,BBBB";
    await projection.save(document);

    const created = batches[0]!.operations.find(
      (op) => op.type === "editor.create",
    ) as Extract<CreationOperation, { type: "editor.create" }>;
    assert.equal(
      created.payload.document.inputConnections?.length,
      0,
      "the stale link is not recreated",
    );
    const clips =
      created.payload.document.data && "tracks" in created.payload.document.data
        ? created.payload.document.data.tracks.flatMap((track) => track.clips)
        : [];
    assert.equal(clips.length, 1, "the clip itself survives");
  }
});

test("a dubbing result exposes only the subtitles it asked for", async () => {
  const { client, snapshot } = emptyProject();
  const fixture = JSON.parse(
    readFileSync(
      new URL("../../fixtures/creation-project.json", import.meta.url),
      "utf8",
    ),
  ) as ProjectSnapshot;
  const item = fixture.canvasItems.find(
    (entry) => entry.binding.role === "generation",
  )!;
  const asset = fixture.assets.find(
    (entry) => entry.id === fixture.results[0]!.asset.assetId,
  )!;
  const job = fixture.jobs[0]!;
  const subtitle = {
    ...asset,
    id: "00000000-0000-4000-8000-0000000000aa",
    kind: "text" as const,
    name: "dub-subtitle-target_srt.srt",
    metadata: { ...asset.metadata, mimeType: "application/x-subrip" },
  };
  const script = {
    ...subtitle,
    id: "00000000-0000-4000-8000-0000000000ac",
    name: "dub-line-script.srt",
  };
  const result = fixture.results[0]!;
  const targetResult = {
    ...result,
    id: "00000000-0000-4000-8000-0000000000ab",
    role: "subtitle",
    variant: "target_srt",
    asset: { ...result.asset, assetId: subtitle.id, kind: "text" },
  } as never;
  const audioJob = (
    parameters: Record<string, unknown>,
    execution: Record<string, unknown> = {},
  ) =>
    ({
      ...job,
      execution: { kind: "audio", targetLanguage: "en", ...execution },
      inputSnapshot: {
        ...job.inputSnapshot,
        spec: {
          ...job.inputSnapshot.spec,
          kind: "audio",
          parameters: {
            creationType: "audio",
            mode: "unified",
            voice: null,
            taskType: "dubbing",
            targetLanguage: "en",
            ...parameters,
          },
        },
      },
    }) as never;
  const wired = (
    parameters: Record<string, unknown>,
    options: { execution?: Record<string, unknown>; returned?: boolean } = {},
  ): ProjectSnapshot => ({
    ...snapshot,
    canvasItems: [item],
    assets: [asset, subtitle, script],
    generationSpecs: fixture.generationSpecs,
    jobs: [audioJob(parameters, options.execution)],
    results: [result, ...(options.returned === false ? [] : [targetResult])],
  });
  const nodeOf = async () =>
    (await new CreationProjection(client).read()).nodes.find(
      (entry) => entry.id === item.id,
    )!;

  client.install(
    wired(
      { subtitleAssetId: script.id },
      { execution: { subtitleAssetId: script.id } },
    ),
  );
  const node = await nodeOf();
  assert.ok(node.data.subtitleSrc?.endsWith(`/${subtitle.id}`));
  assert.equal(node.data.subtitleLanguage, "en");

  client.install(wired({}, { execution: { generateSubtitles: false } }));
  assert.equal((await nodeOf()).data.subtitleSrc, undefined);

  client.install(
    wired(
      { sourceLanguage: "zh", subtitleAssetId: script.id },
      {
        execution: { sourceLanguage: "zh", subtitleAssetId: script.id },
        returned: false,
      },
    ),
  );
  const legacy = await nodeOf();
  assert.equal(legacy.data.subtitleSrc, undefined);
  assert.equal(legacy.data.subtitleLanguage, undefined);
});

// Canvas Media Storage
test("shared embedded video is stored once across nodes and timeline snapshots", () => {
  const src = "data:video/mp4;base64," + "YQ==".repeat(32768);
  const video = createNode(
    "video",
    { x: 0, y: 0 },
    { src, mimeType: "video/mp4" },
  );
  const timeline = createNode("timeline");
  timeline.data.timeline!.tracks[0]!.clips.push({
    id: "clip",
    resource: { id: "media", kind: "video", title: "Video", src },
    inPoint: 0,
    outPoint: 8,
    speed: 1,
    volume: 1,
    muted: false,
  });
  const document = { ...createDocument(), nodes: [video, timeline] };
  const encoded = serializeDocument(document);
  assert.equal(encoded.ok, true);
  if (!encoded.ok) return;
  const wire = JSON.parse(encoded.value);
  assert.equal(wire.version, 2);
  assert.deepEqual(wire.mediaSources, [src]);
  assert.equal(wire.nodes[0].data.src, "opendirector-media:0");
  assert.ok(encoded.value.length < src.length + 10000);
  const canonical = parseDocument(document);
  assert.deepEqual(parseDocument(wire), canonical);
  assert.deepEqual(parseDocument(encoded.value), canonical);
  assert.equal(wire.nodes[0].data.src, "opendirector-media:0");
  assert.equal(video.data.src, src);
});

test("Canvas Media Storage — createDocument / createNode", () => {
  // legacy and unique media documents keep their original format
  {
    const doc = {
      ...createDocument(),
      nodes: [
        createNode(
          "image",
          { x: 0, y: 0 },
          { src: "data:image/png;base64," + "YQ==".repeat(32768) },
        ),
      ],
    };
    const encoded = serializeDocument(doc);
    assert.equal(encoded.ok, true);
    if (encoded.ok) {
      assert.equal(JSON.parse(encoded.value).version, 1);
      assert.deepEqual(parseDocument(encoded.value), { ok: true, value: doc });
    }
  }
  // invalid shared media references fail without mutating the supplied document
  {
    const doc = {
      ...createDocument(),
      version: 2,
      mediaSources: ["data:image/png;base64,YQ=="],
      nodes: [createNode("image", { x: 0, y: 0 }, { src: "opendirector-media:0" })],
    };
    for (const src of [
      "opendirector-media:1",
      "opendirector-media:-1",
      "opendirector-media:0.5",
      "opendirector-media:00",
    ])
      assert.equal(
        parseDocument({
          ...doc,
          nodes: [{ ...doc.nodes[0], data: { ...doc.nodes[0]!.data, src } }],
        }).ok,
        false,
      );
    for (const mediaSources of [
      [],
      ["blob:temporary"],
      ["https://example.com/image.png"],
      [null],
    ])
      assert.equal(parseDocument({ ...doc, mediaSources }).ok, false);
    assert.equal(doc.nodes[0]!.data.src, "opendirector-media:0");
  }
});

test("one staged ZIP entry preserves two distinct asset identities and repeated references", async () => {
  const { CreationClient } = await import("../../../apps/web/src/backend/creationClient.ts");
  const { CreationProjection } = await import("../../../apps/web/src/backend/creationProjection.ts");
  const client = new CreationClient(crypto.randomUUID());
  client.snapshot = { assets: [] } as unknown as typeof client.snapshot;
  const ids = [crypto.randomUUID(), crypto.randomUUID()];
  const src = `opendirector-archive://${crypto.randomUUID()}/${crypto.randomUUID()}/video%2Fmp4`;
  let n = 0;
  client.importArchiveEntry = async () => ({ assetId: "new-" + ++n, revision: 1, kind: "video", fingerprint: "sha256:" + "a".repeat(64) });
  const projection = new CreationProjection(client);
  const imported = [];
  for (const assetId of [ids[0], ids[1], ids[0]]) {
    const ref = await projection.importResource({ kind: "video", title: "same", assetId, src });
    imported.push(ref.assetId);
  }
  assert.deepEqual(imported, ["new-1", "new-2", "new-1"]);
});


test("desktop plans large originals by identity without reading bytes or dropping duplicate checks", async () => {
  const doc = createDocument("Desktop");
  const first = crypto.randomUUID();
  const second = crypto.randomUUID();
  doc.nodes = [first, second].map((id) => createNode("video", undefined, {
    src: "opendirector-asset://" + doc.id + "/" + id, mimeType: "video/mp4",
  }));
  const size = 10 * 1024 ** 3;
  const sha256 = "a".repeat(64);
  const plan = await planCanvasArchive(doc, { read: async () => assert.fail("read project bytes") },
    (src) => ({ assetId: src.split("/").at(-1)!, mimeType: "video/mp4", byteSize: size, sha256 }));
  const paths = Object.keys(plan.sources);
  assert.equal(paths.length, 1);
  assert.deepEqual(plan.sources[paths[0]!], [{ assetId: first }, { assetId: second }]);
  assert.ok(!plan.canvas.includes("opendirector-asset:"));
  const staged = { manifest: plan.manifest, canvas: plan.canvas, operationId: crypto.randomUUID(),
    media: { [paths[0]!]: { token: crypto.randomUUID(), byteSize: size, sha256 } } };
  const result = await readCanvasArchive(staged);
  assert.equal(result.assets, 1);
  assert.match(result.document.nodes[0]!.data.src!, /^opendirector-archive:/);
  assert.equal(result.document.nodes[0]!.data.src, result.document.nodes[1]!.data.src);
  staged.media[paths[0]!]!.byteSize++;
  await assert.rejects(readCanvasArchive(staged));
});

test("Motion restores separate references when two inputs share one archive entry", async () => {
  const doc = createDocument("Motion");
  const ids = [crypto.randomUUID(), crypto.randomUUID()];
  const inputs = ids.map((assetId) => ({
    id: crypto.randomUUID(),
    resource: { id: assetId, assetId, title: "photo.png", kind: "image", mimeType: "image/png",
      src: `opendirector-asset://${doc.id}/${assetId}` },
  }));
  const node = createNode("motion");
  node.data.motion = {
    width: 640, height: 480, fps: 24, duration: 3, inputs,
    web: { version: 1, baseWidth: 640, baseHeight: 480, css: "", script: "",
      theme: { background: "#000000", textColor: "#ffffff", accentColor: "#dddddd" },
      html: inputs.map(({ resource }) => `<img src="${resource.src}">`).join("") },
  } as NonNullable<typeof node.data.motion>;
  doc.nodes = [node];
  const sha256 = "a".repeat(64);
  const plan = await planCanvasArchive(doc, {}, (src) =>
    ({ assetId: src.split("/").at(-1)!, mimeType: "image/png", byteSize: 10, sha256 }));
  const [path] = Object.keys(plan.sources);
  assert.equal(Object.keys(plan.sources).length, 1);
  const restored = await readCanvasArchive({
    manifest: plan.manifest, canvas: plan.canvas, operationId: crypto.randomUUID(),
    media: { [path!]: { token: crypto.randomUUID(), byteSize: 10, sha256 } },
  });
  const client = new CreationClient(crypto.randomUUID());
  client.snapshot = { assets: [] } as unknown as ProjectSnapshot;
  let count = 0;
  client.importArchiveEntry = async () => {
    const index = ++count;
    if (index === 1) await new Promise((resolve) => setTimeout(resolve, 10));
    return { assetId: "new-" + index, revision: 1, kind: "image", fingerprint: "sha256:" + sha256 };
  };
  const projection = new CreationProjection(client);
  const result = await projection["editorInput"](restored.document.nodes[0]!, "motion");
  assert.equal(result.kind, "motion");
  if (result.kind === "motion") {
    assert.equal(count, 2);
    assert.equal(result.data.web?.html, [1, 2].map((i) =>
      `<img src="opendirector-asset://${client.id}/new-${i}">`).join(""));
  }
});

test("plan to read to projection preserves distinct IDs without initial backendAssetId and deduplicates repeats", async () => {
  const doc = createDocument("CrossLayer");
  const idA = crypto.randomUUID();
  const idB = crypto.randomUUID();
  const srcA = `opendirector-asset://${doc.id}/${idA}`;
  const srcB = `opendirector-asset://${doc.id}/${idB}`;
  doc.nodes = [srcA, srcB, srcA].map((src, i) =>
    createNode("video", { x: i * 100, y: 0 }, { src, mimeType: "video/mp4", title: `clip-${i}.mp4` }),
  );
  const sha256 = "b".repeat(64);
  const plan = await planCanvasArchive(doc, {}, (src) =>
    ({ assetId: src.split("/").at(-1)!, mimeType: "video/mp4", byteSize: 64, sha256 }));
  const [path] = Object.keys(plan.sources);
  assert.equal(Object.keys(plan.sources).length, 1);
  assert.deepEqual(plan.sources[path!], [{ assetId: idA }, { assetId: idB }]);
  const restored = await readCanvasArchive({
    manifest: plan.manifest, canvas: plan.canvas, operationId: crypto.randomUUID(),
    media: { [path!]: { token: crypto.randomUUID(), byteSize: 64, sha256 } },
  });
  const client = new CreationClient(crypto.randomUUID());
  client.snapshot = { assets: [] } as unknown as ProjectSnapshot;
  let count = 0;
  client.importArchiveEntry = async () => ({
    assetId: "restored-" + ++count, revision: 1, kind: "video", fingerprint: "sha256:" + sha256,
  });
  const projection = new CreationProjection(client);
  const imported = [];
  for (const node of restored.document.nodes) {
    const ref = await projection.importResource({
      kind: "video",
      title: node.data.title,
      assetId: node.data.backendAssetId,
      src: node.data.src,
    });
    imported.push(ref.assetId);
  }
  assert.deepEqual(imported, ["restored-1", "restored-2", "restored-1"]);
  assert.equal(count, 2);
});

test("generated audio backed by video restores identically on browser inline and desktop staged paths", async () => {
  const sha256 = "c".repeat(64);
  const jobId = crypto.randomUUID();
  const assetId = crypto.randomUUID();
  const run = async (src: string) => {
    const client = new CreationClient(crypto.randomUUID());
    client.snapshot = { assets: [] } as unknown as ProjectSnapshot;
    const calls: { kind: string; name: string; importedFrom?: string }[] = [];
    client.importArchiveEntry = async (_op, _tok, _h, name, kind, importedFrom) => {
      calls.push({ kind, name, importedFrom });
      return { assetId: "v1", revision: 1, kind, fingerprint: "sha256:" + sha256 };
    };
    client.importBlob = async (_blob, name, kind, _h, importedFrom) => {
      calls.push({ kind, name, importedFrom });
      return { assetId: "v1", revision: 1, kind, fingerprint: "sha256:" + sha256 };
    };
    const projection = new CreationProjection(client);
    const ref = await projection.importResource({
      kind: "audio",
      title: "Track",
      assetId,
      src,
      importedFrom: "generated",
    });
    return { ref, calls, jobId };
  };
  const inline = await run("data:video/mp4;base64,AAAA");
  const staged = await run(`opendirector-archive://${crypto.randomUUID()}/${crypto.randomUUID()}/video%2Fmp4`);
  assert.deepEqual(staged.calls, inline.calls);
  assert.equal(staged.calls[0]!.kind, "video");
  assert.equal(staged.calls[0]!.importedFrom, "generated");
  assert.match(staged.calls[0]!.name, /\.mp4$/i);
});
