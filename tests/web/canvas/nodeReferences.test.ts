import { promptSourcesMatch } from "../../../apps/web/src/features/canvas/workspace/firstEdit.ts";
import { projectFrameCommand } from "../../../apps/web/src/features/canvas/generationReferenceEdit.ts";
import assert from "node:assert/strict";
import test from "node:test";
import { loadNodeReferences, NODE_REFERENCE_BATCH } from "../../../apps/web/src/backend/referenceCatalog.ts";
import {
  floatingReferencePort,
  referencePortDirection,
  referencePortIcon,
  referencePortMetrics,
  restingReferencePort,
  REFERENCE_PORT_ICON_SIZE,
  REFERENCE_PORT_MAX_SIZE,
  REFERENCE_PORT_SIZE,
} from "../../../apps/web/src/features/canvas/connectionPorts.ts";
import {
  createNode,
  applyCommand,
  createDocument,
  type CanvasDocument,
  mapSettingsNodeReferences,
} from "../../../apps/web/src/features/providers/model.ts";
import { canStartReference, referenceIssue } from "../../../apps/web/src/features/canvas/connectionPolicy.ts";
import { incomingReferenceNodes } from "../../../apps/web/src/features/canvas/generationReferenceContent.ts";
import { referenceContentCommand } from "../../../apps/web/src/features/canvas/generationReferenceEdit.ts";
import {
  referenceIsOffCanvas,
  type ReferenceAsset,
} from "../../../apps/web/src/features/assistant/chatReferenceContent.ts";
import {
  backendAspectRatios,
  type ModelConfig,
  canvasReferenceFrameTime,
  canvasReferenceRole,
  keyframeFrame,
  pinnedFrameSeconds,
} from "../../../apps/web/src/backend/rules.ts";
import { getNodeGenerationSettings } from "../../../apps/web/src/features/canvas/generationSettings.ts";
import {
  generationDefaults,
  generationActiveReferences,
  generationBlocker,
} from "../../../apps/web/src/features/canvas/generationCatalog.ts";
import { createHistory, recordChange, undo } from "../../../apps/web/src/features/canvas/history.ts";
import { parseDocument, serializeDocument } from "../../../apps/web/src/features/canvas/storage.ts";
import {
  initializeConnectedFrames,
  modelFrameCapabilities,
} from "../../../apps/web/src/features/canvas/frameReferences.ts";
import { readFileSync } from "node:fs";
import { CreationClient, type CreationOperation } from "../../../apps/web/src/backend/creationClient.ts";
import { CreationProjection } from "../../../apps/web/src/backend/creationProjection.ts";
import { continuesOwnClip } from "../../../apps/web/src/features/canvas/nodeActionWorkflow.ts";
import type {
  CanvasItem,
  GenerationSpec,
  ProjectSnapshot,
} from "../../../apps/web/src/contracts/generated.ts";

test("first edit compares only the final prompt's sources with the initiating snapshot", () => {
  const basis = JSON.parse(
    readFileSync(new URL("../../fixtures/creation-project.json", import.meta.url), "utf8"),
  ) as ProjectSnapshot;
  const image = basis.canvasItems.find(item => item.kind === "image" && item.binding.role === "material")!;
  const generated = basis.canvasItems.find(item => item.binding.role === "generation")!;
  const subject = basis.canvasItems.find(item => item.kind === "subject")!;
  const asset = basis.assets.find(item => item.kind === "image")!;
  const mention = (nodeId: string) => ({ type: "reference" as const, nodeId, assetId: "node:" + nodeId, name: "Source" });
  const text = { type: "text" as const, text: "Opening" };
  const prompt = [text, mention(image.id)];
  const changed = {
    ...basis, eventCursor: basis.eventCursor + 1,
    canvasItems: basis.canvasItems.map(item => item === image ? { ...item, revision: item.revision + 1 } : item),
  };
  const removed = { ...changed, canvasItems: basis.canvasItems.filter(item => item !== image) };
  assert.equal(promptSourcesMatch(basis, changed, [text], []), true);
  assert.equal(promptSourcesMatch(basis, changed, prompt, []), false);
  assert.equal(promptSourcesMatch(basis, removed, prompt, []), false);
  assert.equal(promptSourcesMatch(removed, basis, prompt, []), false);
  assert.equal(promptSourcesMatch(basis, changed, [text, mention(subject.id)], []), true);
  assert.equal(promptSourcesMatch(basis, {
    ...basis, generationSpecs: basis.generationSpecs.map(spec => ({ ...spec, revision: spec.revision + 1 })),
  }, [mention(generated.id)], []), false);
  assert.equal(promptSourcesMatch(basis, {
    ...basis, editorDocuments: basis.editorDocuments.map(editor => ({ ...editor, revision: editor.revision + 1 })),
  }, [mention(subject.id)], []), false);
  const added = createNode("image", undefined, { backendAssetId: asset.id });
  for (const reference of [
    mention(image.id), mention(added.id),
    { type: "reference" as const, binding: "asset" as const, assetId: asset.id, name: asset.name },
  ]) {
    assert.equal(promptSourcesMatch(basis, basis, [reference], [added]), true);
    assert.equal(promptSourcesMatch(basis, {
      ...basis, assets: basis.assets.map(entry => entry === asset ? { ...asset, revision: asset.revision + 1 } : entry),
    }, [reference], [added]), false);
    assert.equal(promptSourcesMatch(basis, {
      ...basis, assets: basis.assets.filter(entry => entry !== asset),
    }, [reference], [added]), false);
  }
});

// Node References
test("a large canvas selection reads its node references in server-sized batches", async () => {
  const original = globalThis.fetch;
  const reads: string[][] = [];
  globalThis.fetch = async (url) => {
    const ids = new URL(String(url), "http://local").searchParams.getAll("nodeId");
    reads.push(ids);
    return Response.json(ids.map((nodeId) => ({ id: `asset-${nodeId}`, nodeId, available: true })));
  };
  try {
    const ids = Array.from({ length: NODE_REFERENCE_BATCH * 2 + 1 }, (_, index) => `node-${index}`);
    const rows = await loadNodeReferences("project", ids);
    // The server accepts at most 64 nodeId values per read.
    assert.deepEqual(reads.map((batch) => batch.length), [64, 64, 1]);
    assert.deepEqual(rows.map((row) => row.nodeId), ids);
    reads.length = 0;
    await loadNodeReferences("project", ids.slice(0, 1));
    assert.deepEqual(reads, [["node-0"]]);
  } finally {
    globalThis.fetch = original;
  }
});

// Node Reference Ports
const bounds = { x: 100, y: 100, width: 300, height: 300 };

test("Node Reference Ports — asset ports require usable content while empty generation ports stay discoverable", () => {
  // asset ports require usable content while empty generation ports stay discoverable
  {
    for (const kind of ["image", "video", "audio"] as const) {
      const asset = createNode(kind, undefined, {
        mediaRole: "asset",
        src: `data:${kind}/fixture`,
        assetState: "ready",
      });
      assert.equal(canStartReference(asset), true, kind);
      assert.equal(referencePortDirection(asset), "out", kind);
      assert.equal(
        canStartReference({
          ...asset,
          data: { ...asset.data, assetState: "missing" },
        }),
        false,
        kind,
      );
      assert.equal(
        canStartReference(createNode(kind, undefined, { mediaRole: "asset" })),
        false,
        kind,
      );
      const emptyGeneration = createNode(kind);
      assert.equal(canStartReference(emptyGeneration), true, kind);
      assert.equal(referencePortDirection(emptyGeneration), "in", kind);
    }
  }
  // resting port keeps its screen size cap and a six pixel gap to the node
  {
    for (const zoom of [0.08, 0.6, 1, 1.5, 4, 8]) {
      const metrics = referencePortMetrics(zoom);
      assert.ok(
        Math.abs(
          metrics.diameter * zoom -
            Math.min(REFERENCE_PORT_SIZE * zoom, REFERENCE_PORT_MAX_SIZE),
        ) < 1e-8,
      );
      // The drawn plus stays proportional to the circle at every zoom.
      assert.ok(
        Math.abs(metrics.iconSize - REFERENCE_PORT_ICON_SIZE * metrics.scale) <
          1e-8,
      );
      assert.ok(REFERENCE_PORT_ICON_SIZE < REFERENCE_PORT_SIZE);
      const resting = restingReferencePort(bounds, "right", zoom);
      assert.ok(
        Math.abs((resting.point.x - 400 - metrics.diameter / 2) * zoom - 6) <
          1e-8,
      );
    }
  }
  // enlarged ports keep their node gutter while following the nearby pointer
  {
    for (const zoom of [0.08, 0.6, 1, 4, 8]) {
      const metrics = referencePortMetrics(zoom);
      const outset = metrics.diameter / 2 + 6 / zoom;
      const rest = restingReferencePort(bounds, "right", zoom);
      const near = { x: rest.point.x + 24 / zoom, y: rest.point.y };
      const active = floatingReferencePort(
        bounds,
        near,
        zoom,
        undefined,
        outset,
      )!;
      assert.equal(active.side, "right");
      assert.ok(Math.abs((active.point.x - rest.point.x) * zoom - 12) < 1e-8);
      const inward = floatingReferencePort(
        bounds,
        { x: 400 + 1 / zoom, y: 250 },
        zoom,
        "right",
        outset,
      )!;
      assert.ok((inward.point.x - 400 - metrics.diameter / 2) * zoom >= 4 - 1e-8);
      assert.equal(
        floatingReferencePort(bounds, { x: 250, y: 250 }, zoom, "right", outset),
        null,
      );
      assert.equal(
        floatingReferencePort(
          bounds,
          { x: rest.point.x + 50 / zoom, y: rest.point.y },
          zoom,
          "right",
          outset,
        ),
        null,
      );
    }
  }
  // port arrows follow what a node can actually give and take
  {
    const sides = ["top", "right", "bottom", "left"] as const;
    const glyphs = (direction: "in" | "out" | "both") =>
      sides.map((side) => referencePortIcon(side, direction));

    const asset = createNode("image", undefined, {
      src: "data:image/fixture",
      mediaRole: "asset",
    });
    assert.equal(referencePortDirection(asset), "out");
    assert.deepEqual(glyphs("out"), [
      "arrowUp",
      "arrowRight",
      "arrowDown",
      "arrowLeft",
    ]);

    // An empty generation node cannot be a source, so its ports point inwards.
    for (const node of [
      createNode("image"),
      createNode("video"),
      createNode("audio"),
      createNode("text"),
      createNode("subject"),
    ]) {
      assert.equal(referencePortDirection(node), "in", node.type);
      assert.deepEqual(glyphs("in"), [
        "arrowDown",
        "arrowLeft",
        "arrowUp",
        "arrowRight",
      ]);
    }

    // Content makes the same node both a source and a target.
    for (const node of [
      createNode("image", undefined, { src: "data:image/fixture" }),
      createNode("text", undefined, { text: "written" }),
    ]) {
      assert.equal(referencePortDirection(node), "both", node.type);
      assert.deepEqual(glyphs("both"), [
        "referenceArrowsVertical",
        "referenceArrowsHorizontal",
        "referenceArrowsVertical",
        "referenceArrowsHorizontal",
      ]);
    }

    const missing = createNode("image", undefined, {
      src: "data:image/fixture",
      mediaRole: "generation",
      assetState: "missing",
    });
    assert.equal(referencePortDirection(missing), "in");
    // A port whose owner is no longer rendered keeps the two-direction glyph.
    assert.equal(referencePortDirection(undefined), "both");
  }
});

// Node Version References
test("Node Version References — reference decoration tracks source visibility, not matching assets or history versions", () => {
  // reference decoration tracks source visibility, not matching assets or history versions
  {
    const visible = new Set(["current-source"]);
    const part = {
      type: "reference" as const,
      assetId: "asset",
      name: "Reference",
      nodeId: "hidden-source",
    };
    const asset: ReferenceAsset = {
      id: "asset",
      name: "Reference",
      type: "image/png",
      size: 1,
      fingerprint: "same",
      nodeId: "current-source",
    };
    assert.equal(referenceIsOffCanvas(part, asset, visible), true);
    assert.equal(
      referenceIsOffCanvas({ ...part, nodeId: "current-source" }, asset, visible),
      false,
    );
    const pinned = { ...part, binding: "asset" as const };
    assert.equal(
      referenceIsOffCanvas(
        pinned,
        { ...asset, logicalNodeId: "hidden-source" },
        visible,
      ),
      true,
    );
    assert.equal(
      referenceIsOffCanvas(
        pinned,
        { ...asset, logicalNodeId: "current-source" },
        visible,
      ),
      false,
    );
    assert.equal(
      referenceIsOffCanvas({ ...part, nodeId: undefined }, undefined, visible),
      true,
    );
  }
  // fixed historical edge retains its identity while editing prompt and upstream content
  {
    const source = createNode("text", undefined, {
      text: "new source",
      title: "Source",
    });
    const target = createNode("text", undefined, {
      title: "Target",
      text: "old output",
      prompt: "@Old text",
      promptContent: [
        {
          type: "reference",
          assetId: "old-asset",
          referenceId: "pin",
          binding: "asset",
          name: "Old text",
          fingerprint: "old",
        },
      ],
    });
    const doc = {
      ...createDocument(),
      nodes: [source, target],
      edges: [
        {
          id: "pin",
          source: source.id,
          target: target.id,
          referenceBinding: "pinned" as const,
        },
      ],
    };
    assert.deepEqual(incomingReferenceNodes(doc, target.id), []);
    const changed = applyCommand(doc, {
      type: "update-node",
      id: source.id,
      patch: { data: { text: "third source" } },
    });
    assert.deepEqual(
      changed.nodes[1]!.data.promptContent,
      target.data.promptContent,
    );
    const content = [
      ...target.data.promptContent!,
      { type: "text" as const, text: " more" },
    ];
    const edited = applyCommand(
      changed,
      referenceContentCommand(changed, target.id, content),
    );
    assert.equal(edited.edges[0]?.id, "pin");
    assert.deepEqual(edited.nodes[1]!.data.promptContent, content);
    const disconnected = applyCommand(edited, {
      type: "remove-edges",
      ids: ["pin"],
    });
    assert.equal(disconnected.edges.length, 0);
    assert.deepEqual(disconnected.nodes[1]!.data.promptContent, [
      { type: "text", text: " more" },
    ]);
    assert.equal(disconnected.nodes[0]!.data.text, "third source");
  }
});

// Frame References
const image = () =>
  createNode("image", undefined, {
    src: "data:image/png;base64,fixture",
    assetState: "ready",
  });
const video = (backend = false) =>
  createNode("video", undefined, {
    settings: {
      ...generationDefaults("video"),
      videoMode: "first-last",
      ...(backend ? { modelConfigId: crypto.randomUUID() } : {}),
    },
  });
const connect = (doc: CanvasDocument, source: string, target: string) =>
  applyCommand(doc, {
    type: "add-edge",
    edge: { id: crypto.randomUUID(), source, target },
  });

test("selecting a project image as last frame does not auto-fill the first frame", () => {
  const a = image(), b = image(), target = video();
  const doc = { ...createDocument(), nodes: [target, a] };
  const last = applyCommand(doc, projectFrameCommand(doc, target, a, "lastFrameNodeId"));
  assert.equal(last.nodes[0]!.data.settings?.firstFrameNodeId, undefined);
  assert.equal(last.nodes[0]!.data.settings?.lastFrameNodeId, a.id);
  const both = applyCommand(last, projectFrameCommand(last, last.nodes[0]!, b, "firstFrameNodeId"));
  assert.equal(both.nodes[0]!.data.settings?.firstFrameNodeId, b.id);
  assert.equal(both.nodes[0]!.data.settings?.lastFrameNodeId, a.id);
  assert.equal(both.edges.length, 2);
  const reuse = (protocol: "runninghub" | undefined) => applyCommand(
    both, projectFrameCommand(both, both.nodes[0]!, a, "firstFrameNodeId", protocol),
  );
  const reused = reuse(undefined);
  assert.deepEqual(reused.edges, both.edges);
  assert.equal(reused.nodes[0]!.data.settings?.firstFrameNodeId, a.id);
  assert.equal(reused.nodes[0]!.data.settings?.lastFrameNodeId, a.id);
  assert.equal(reuse("runninghub").nodes[0]!.data.settings?.lastFrameNodeId, undefined);
  assert.equal(both.hiddenNodes?.[0]?.id, b.id);
  assert.throws(() => projectFrameCommand(both, both.nodes[0]!, image(), "lastFrameNodeId"));
});

test("Frame References — image / video", () => {
  // image connections fill first/last slots atomically, reject a third input and undo together
  {
    const a = image(),
      b = image(),
      c = image(),
      target = video();
    const initial = { ...createDocument(), nodes: [a, b, c, target] };
    const first = connect(initial, a.id, target.id),
      second = connect(first, b.id, target.id);
    const settings = second.nodes.at(-1)!.data.settings!;
    assert.equal(settings.firstFrameNodeId, a.id);
    assert.equal(settings.lastFrameNodeId, b.id);
    assert.deepEqual(
      generationActiveReferences(settings, [a, b]).map((ref) => [
        ref.node.id,
        ref.role,
      ]),
      [
        [a.id, "firstFrame"],
        [b.id, "lastFrame"],
      ],
    );
    assert.equal(
      referenceIssue(second, c.id, target.id),
      "frame_capacity_exceeded",
    );
    assert.equal(connect(second, c.id, target.id), second);
    assert.deepEqual(
      undo(recordChange(createHistory(first), second)).present,
      first,
    );
    assert.equal(
      referenceIssue(
        {
          ...second,
          edges: [
            ...second.edges,
            {
              id: "result",
              source: c.id,
              target: target.id,
              intent: "post_edit_result",
            },
          ],
        },
        c.id,
        target.id,
      ),
      "frame_capacity_exceeded",
    );
    const saved = serializeDocument(second);
    assert.ok(saved.ok);
    if (saved.ok) {
      const parsed = parseDocument(saved.value);
      assert.ok(parsed.ok);
      if (parsed.ok)
        assert.deepEqual(parsed.value.nodes.at(-1)!.data.settings, settings);
    }
  }
  // switching mode fills connected images while explicit selection and clearing stay intact
  {
    const a = image(),
      b = image(),
      target = video();
    target.data.settings!.videoMode = "reference";
    let doc = connect(
      connect({ ...createDocument(), nodes: [a, b, target] }, a.id, target.id),
      b.id,
      target.id,
    );
    doc = applyCommand(doc, {
      type: "update-node",
      id: target.id,
      patch: {
        data: {
          settings: {
            ...target.data.settings!,
            videoMode: "first-last",
            firstFrameNodeId: b.id,
          },
        },
      },
    });
    let current = doc.nodes.at(-1)!;
    assert.equal(current.data.settings!.firstFrameNodeId, b.id);
    assert.equal(current.data.settings!.lastFrameNodeId, a.id);
    doc = applyCommand(doc, {
      type: "update-node",
      id: target.id,
      patch: {
        data: {
          settings: { ...current.data.settings!, firstFrameNodeId: undefined },
        },
      },
    });
    current = doc.nodes.at(-1)!;
    assert.equal(current.data.settings!.firstFrameNodeId, undefined);
    const edited = applyCommand(doc, {
      type: "update-node",
      id: target.id,
      patch: { data: { prompt: "more instructions" } },
    });
    assert.equal(edited.nodes.at(-1)!.data.settings!.firstFrameNodeId, undefined);
    const removed = applyCommand(edited, {
      type: "remove-edges",
      ids: [edited.edges[0]!.id],
    });
    assert.equal(removed.nodes.at(-1)!.data.settings!.lastFrameNodeId, undefined);
  }
  // existing frame-mode documents pick up connected images once and preserve explicit clearing on reopen
  {
    const a = image(),
      b = image(),
      target = video();
    const original = {
      ...createDocument(),
      nodes: [a, b, target],
      edges: [
        { id: "a", source: a.id, target: target.id },
        { id: "b", source: b.id, target: target.id },
      ],
    };
    const opened = initializeConnectedFrames(original);
    assert.equal(opened.nodes.at(-1)!.data.settings!.firstFrameNodeId, a.id);
    assert.equal(opened.nodes.at(-1)!.data.settings!.lastFrameNodeId, b.id);
    const current = opened.nodes.at(-1)!;
    const cleared = applyCommand(opened, {
      type: "update-node",
      id: target.id,
      patch: {
        data: {
          settings: { ...current.data.settings!, firstFrameNodeId: undefined },
        },
      },
    });
    const saved = serializeDocument(cleared);
    assert.ok(saved.ok);
    if (saved.ok) {
      const parsed = parseDocument(saved.value);
      assert.ok(parsed.ok);
      if (parsed.ok) {
        const reopened = initializeConnectedFrames(parsed.value);
        assert.equal(
          reopened.nodes.at(-1)!.data.settings!.firstFrameNodeId,
          undefined,
        );
        assert.equal(reopened.nodes.at(-1)!.data.settings!.lastFrameNodeId, b.id);
      }
    }
    assert.equal(
      original.nodes.at(-1)!.data.settings!.firstFrameNodeId,
      undefined,
    );
  }
  // first-frame-only adapters fill the first slot without creating an unsupported tail
  {
    const a = image(),
      b = image(),
      target = video(true);
    const doc = connect(
      connect({ ...createDocument(), nodes: [a, b, target] }, a.id, target.id),
      b.id,
      target.id,
    );
    assert.equal(doc.nodes.at(-1)!.data.settings!.firstFrameNodeId, a.id);
    assert.equal(doc.nodes.at(-1)!.data.settings!.lastFrameNodeId, undefined);
  }
  // configured models that declare a last frame fill both slots in edge order
  {
    const a = image(),
      b = image(),
      target = video(true);
    const configId = target.data.settings!.modelConfigId!;
    const frames = modelFrameCapabilities([
      {
        id: configId,
        inputRules: { frameRoles: ["first_frame", "last_frame"] },
      } as never,
    ]);
    let doc: CanvasDocument = { ...createDocument(), nodes: [a, b, target] };
    for (const source of [a, b])
      doc = applyCommand(
        doc,
        {
          type: "add-edge",
          edge: { id: crypto.randomUUID(), source: source.id, target: target.id },
        },
        frames,
      );
    const settings = doc.nodes.at(-1)!.data.settings!;
    assert.equal(settings.firstFrameNodeId, a.id);
    assert.equal(settings.lastFrameNodeId, b.id);
  }
});

test("Frame References — video", () => {
  // frame capabilities reach slots filled by a batch or a switch to first-last mode
  {
    const a = image(),
      b = image(),
      target = video(true);
    target.data.settings!.videoMode = "reference";
    const configId = target.data.settings!.modelConfigId!;
    const frames = modelFrameCapabilities([
      {
        id: configId,
        inputRules: { frameRoles: ["first_frame", "last_frame"] },
      } as never,
    ]);
    const edges = [a, b].map((source) => ({
      type: "add-edge" as const,
      edge: { id: crypto.randomUUID(), source: source.id, target: target.id },
    }));
    let doc = applyCommand(
      { ...createDocument(), nodes: [a, b, target] },
      { type: "batch", commands: edges },
      frames,
    );
    doc = applyCommand(
      doc,
      {
        type: "update-node",
        id: target.id,
        patch: {
          data: {
            settings: { ...target.data.settings!, videoMode: "first-last" },
          },
        },
      },
      frames,
    );
    const settings = doc.nodes.at(-1)!.data.settings!;
    assert.equal(settings.firstFrameNodeId, a.id);
    assert.equal(settings.lastFrameNodeId, b.id);
  }
  // unknown or first-frame-only configured models never receive a last frame
  {
    const target = video(true);
    const settings = target.data.settings!;
    assert.equal(modelFrameCapabilities([]).supportsLastFrame(settings), false);
    assert.equal(
      modelFrameCapabilities([
        {
          id: settings.modelConfigId!,
          inputRules: { frameRoles: ["first_frame"] },
        } as never,
      ]).supportsLastFrame(settings),
      false,
    );
    assert.equal(
      modelFrameCapabilities([]).supportsLastFrame({
        ...settings,
        modelConfigId: undefined,
      }),
      true,
    );
  }
  // over-limit reference mode cannot switch to frames or submit a legacy over-limit draft
  {
    const images = [image(), image(), image()],
      target = video();
    target.data.settings!.videoMode = "reference";
    let doc = { ...createDocument(), nodes: [...images, target] };
    for (const source of images) doc = connect(doc, source.id, target.id);
    const settings = {
      ...target.data.settings!,
      videoMode: "first-last" as const,
    };
    assert.equal(
      applyCommand(doc, {
        type: "update-node",
        id: target.id,
        patch: { data: { settings } },
      }),
      doc,
    );
    assert.match(generationBlocker(settings, images)!, /最多连接 2/);
    const removed = applyCommand(doc, {
      type: "remove-edges",
      ids: [doc.edges.at(-1)!.id],
    });
    const switched = applyCommand(removed, {
      type: "update-node",
      id: target.id,
      patch: { data: { settings } },
    });
    assert.equal(
      switched.nodes.at(-1)!.data.settings!.firstFrameNodeId,
      images[0]!.id,
    );
    assert.equal(
      switched.nodes.at(-1)!.data.settings!.lastFrameNodeId,
      images[1]!.id,
    );
  }
  // Prime normalizes UHD and DCI on frame connection and reload, including Auto at 4K
  {
    const source = image();
    const target = video(true);
    const initial = target.data.settings!;
    const config = {
      id: initial.modelConfigId!, kind: "video", modelId: "happywan-prime", protocol: "happywan_video",
      inputRules: {
        profile: "happywan", frameRoles: ["first_frame", "last_frame"], videoModes: ["first_frame"],
        aspectRatios: ["16:9", "9:16"], aspectRatiosByResolution: { "4K": ["16:9", "17:9", "9:16"] },
        frameAspectRatiosByResolution: { "4K": ["9:16"] },
        videoCapabilities: { defaultResolution: "4K", outputs: [] },
      },
    } as unknown as ModelConfig;
    const frames = modelFrameCapabilities([config]);
    for (const resolution of ["4K", "auto", "1080P"]) {
      for (const aspectRatio of ["16:9", "17:9", "9:16"]) {
        const settings = { ...initial, resolution, aspectRatio };
        const fourK = resolution !== "1080P";
        assert.equal(backendAspectRatios(settings, config).includes("17:9"), fourK);
        if (!fourK && aspectRatio === "17:9") continue;
        const node = { ...target, data: { ...target.data, settings } };
        const doc = applyCommand({ ...createDocument(), nodes: [source, node] }, {
          type: "add-edge", edge: { id: crypto.randomUUID(), source: source.id, target: node.id },
        }, frames);
        const connected = doc.nodes.at(-1)!.data.settings!;
        const expected = fourK && aspectRatio !== "9:16" ? "auto" : aspectRatio;
        assert.equal(connected.firstFrameNodeId, source.id);
        assert.equal(connected.aspectRatio, expected);
        assert.equal(backendAspectRatios(connected, config).includes("16:9"), !fourK);
        node.data.settings = { ...settings, lastFrameNodeId: source.id };
        assert.equal(getNodeGenerationSettings(node, [config]).aspectRatio, expected);
      }
    }
  }
});

// Keyframe References
const follow = (id: string) => ({ binding: "follow_current", role: "reference", source: { id } });

test("Keyframe References — a pinned image becomes a keyframe at its time in milliseconds", () => {
  // a pinned image becomes a keyframe at its time in milliseconds
  {
    const settings = { videoMode: "reference" as const, pinnedFrames: [{ nodeId: "pose", seconds: 1.25 }] };
    assert.equal(canvasReferenceRole(settings, "image", follow("pose")), "keyframe");
    assert.equal(canvasReferenceFrameTime(settings, "image", follow("pose")), 1250);
    assert.equal(canvasReferenceRole(settings, "image", follow("costume")), "reference");
    assert.equal(canvasReferenceFrameTime(settings, "image", follow("costume")), undefined);
  }
  // pins apply to images in reference mode only
  {
    const pinnedFrames = [{ nodeId: "clip", seconds: 2 }];
    assert.equal(pinnedFrameSeconds({ videoMode: "reference", pinnedFrames }, "video", "clip"), undefined);
    for (const videoMode of ["first-last", "continuation", "control"] as const)
      assert.equal(pinnedFrameSeconds({ videoMode, pinnedFrames }, "image", "clip"), undefined);
    assert.equal(pinnedFrameSeconds({ pinnedFrames }, "image", "clip"), 2);
    assert.equal(canvasReferenceRole({ videoMode: "control", pinnedFrames }, "video", follow("clip")), "control");
  }
  // a pinned asset version is not tied to a canvas node, so it keeps its stored role
  {
    const settings = { videoMode: "reference" as const, pinnedFrames: [{ nodeId: "pose", seconds: 1 }] };
    const pinnedAsset = { binding: "pinned", role: "reference", source: { assetId: "pose" } };
    assert.equal(canvasReferenceFrameTime(settings, "image", pinnedAsset), undefined);
    assert.equal(canvasReferenceRole(settings, "image", pinnedAsset), "reference");
  }
  // a keyframe on a pinned asset version keeps its role and time through a canvas save
  {
    const stored = { binding: "pinned", role: "keyframe", frameTimeMs: 1250, source: { assetId: "pose" } };
    for (const settings of [{ videoMode: "reference" as const }, {}]) {
      assert.equal(canvasReferenceRole(settings, "image", stored), "keyframe");
      assert.equal(canvasReferenceFrameTime(settings, "image", stored), 1250);
    }
    for (const videoMode of ["first-last", "continuation", "control"] as const) {
      assert.equal(canvasReferenceRole({ videoMode }, "image", stored), "reference");
      assert.equal(canvasReferenceFrameTime({ videoMode }, "image", stored), undefined);
    }
  }
  // times are compared as the output frames they land on
  {
    assert.equal(keyframeFrame(1), 24);
    assert.equal(keyframeFrame(1.02), 24);
    assert.equal(keyframeFrame(1.05), 25);
    assert.equal(keyframeFrame(4.4583), Math.round((4458 * 24) / 1000));
  }
});

test("Keyframe References — a copied node keeps its keyframe times on the copied pictures", async () => {
  // a copied node keeps its keyframe times on the copied pictures
  {
    const settings = {
      videoMode: "reference" as const,
      firstFrameNodeId: "first",
      pinnedFrames: [{ nodeId: "pose", seconds: 1.25 }, { nodeId: "left-behind", seconds: 3 }],
    };
    const copies: Record<string, string> = { first: "first-copy", pose: "pose-copy" };
    const mapped = mapSettingsNodeReferences(settings as never, (id) => copies[id]);
    assert.deepEqual(mapped.pinnedFrames, [{ nodeId: "pose-copy", seconds: 1.25 }]);
    assert.equal(mapped.firstFrameNodeId, "first-copy");
    assert.deepEqual(settings.pinnedFrames.map((frame) => frame.nodeId), ["pose", "left-behind"]);
    const same = { videoMode: "reference" as const, pinnedFrames: [{ nodeId: "pose", seconds: 1 }] };
    assert.equal(mapSettingsNodeReferences(same as never, (id) => id), same);
    const none = mapSettingsNodeReferences(same as never, () => undefined);
    assert.equal(none.pinnedFrames, undefined);
  }
  // extend continues only a clip the same model configuration generated
  {
    const jobs = [
      { id: "by-pika", inputSnapshot: { model: { modelConfigId: "pika" } } },
      { id: "by-other", inputSnapshot: { model: { modelConfigId: "other" } } },
    ];
    const clip = (source: string, jobId?: string, modelConfigId = "pika") =>
      ({ data: { generationProvenance: { source, jobId }, settings: { modelConfigId } } }) as never;
    assert.equal(continuesOwnClip(clip("generated", "by-pika"), jobs, "pika"), true);
    assert.equal(continuesOwnClip(clip("upload"), jobs, "pika"), false);
    assert.equal(continuesOwnClip(clip("edited", "by-pika"), jobs, "pika"), false);
    assert.equal(continuesOwnClip(clip("generated", "by-other"), jobs, "pika"), false);
    assert.equal(continuesOwnClip(clip("generated", "by-pika"), jobs, undefined), false);
    assert.equal(continuesOwnClip(clip("generated", "unknown-job"), jobs, "pika"), false);
    assert.equal(continuesOwnClip({ data: {} } as never, jobs, "pika"), false);
  }
  // a node switched to another model after generating does not continue the old model's clip
  {
    const jobs = [{ id: "by-pika", inputSnapshot: { model: { modelConfigId: "pika" } } }];
    const switched = {
      data: { generationProvenance: { source: "generated", jobId: "by-pika" }, settings: { modelConfigId: "native-h3" } },
    } as never;
    assert.equal(continuesOwnClip(switched, jobs, "native-h3"), false);
  }
  // a canvas save rewrites a changed keyframe time and leaves a pinned-asset keyframe alone
  {
    const base = JSON.parse(
      readFileSync(new URL("../../fixtures/creation-project.json", import.meta.url), "utf8"),
    ) as ProjectSnapshot;
    const picture = {
      ...base.canvasItems.find((item) => item.kind === "image" && item.binding.role === "material")!,
      editors: [],
    } as CanvasItem;
    const asset = base.assets.find((entry) => entry.kind === "image")!;
    const spec = {
      ...base.generationSpecs.find((entry) => entry.kind === "image")!,
      kind: "video",
      currentResultId: null,
      parameters: { videoMode: "reference", durationSeconds: 5, aspectRatio: "9:16", generateAudio: true },
    } as GenerationSpec;
    const video = {
      ...base.canvasItems.find((item) => item.kind === "image" && item.binding.role === "generation")!,
      kind: "video",
      binding: { role: "generation", materialOverride: null, objectRef: { objectType: "generation_spec", id: spec.id } },
      editors: [],
    } as CanvasItem;
    const shared = { projectId: base.project.id, revision: 1, targetSpecId: spec.id, role: "keyframe", active: true };
    const following = {
      ...shared, id: crypto.randomUUID(), order: 0, frameTimeMs: 1250,
      binding: "follow_current", source: { objectType: "canvas_item", id: picture.id },
    };
    const pinned = {
      ...shared, id: crypto.randomUUID(), order: 1, frameTimeMs: 4000,
      binding: "pinned", source: { assetId: asset.id, revision: asset.revision, fingerprint: asset.fingerprint, kind: "image" },
    };
    const snapshot = {
      ...base, canvasItems: [picture, video], generationSpecs: [spec], references: [following, pinned],
      editorDocuments: [], jobs: [], results: [],
    } as unknown as ProjectSnapshot;
    const client = new CreationClient(base.project.id);
    client.install(snapshot);
    client.view = async () => ({
      projectId: client.id, clientId: crypto.randomUUID(), viewport: { x: 0, y: 0, zoom: 1 },
      selectedItemIds: [], activeEditorId: null, playheads: [], generationCounts: {},
    });
    const batches: CreationOperation[][] = [];
    client.batch = async (operations) => {
      batches.push(operations);
      return undefined;
    };
    const projection = new CreationProjection(client);
    const restored = await projection.read();
    const settings = restored.nodes.find((node) => node.id === video.id)!.data.settings!;
    assert.deepEqual(settings.pinnedFrames, [{ nodeId: picture.id, seconds: 1.25 }]);
    projection.baseline = restored;
    projection.basis = snapshot;
    const next = structuredClone(restored);
    next.nodes.find((node) => node.id === video.id)!.data.settings!.pinnedFrames = [{ nodeId: picture.id, seconds: 2 }];
    await projection.save(next);
    const rewritten = batches.flat().flatMap((operation) =>
      operation.type === "reference.update"
        ? [[operation.payload.reference.id, operation.payload.reference.role, operation.payload.reference.frameTimeMs]]
        : [],
    );
    assert.deepEqual(rewritten, [[following.id, "keyframe", 2000]]);
  }
});
