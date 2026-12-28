import assert from "node:assert/strict";
import test from "node:test";
import { rebaseCanvasDocument, resolveNodeConflicts } from "../../../apps/web/src/backend/canvasRebase.ts";
import { checkConflictChoices } from "../../../apps/web/src/features/canvas/workspace/canvasConflictStore.ts";
import { SaveQueue } from "../../../apps/web/src/features/canvas/saveQueue.ts";
import {
  type CanvasDocument,
  type CanvasNode,
  createDocument,
  createNode,
  applyCommand,
} from "../../../apps/web/src/features/providers/model.ts";
import type {
  CharacterWorkshopData,
  WorkshopRun,
  WorkshopSegment,
} from "../../../apps/web/src/contracts/generated";
import {
  isWorkshopVideoCandidate,
  isWorkshopVideoPreview,
  matchingPrompt,
  workshopCurrentCandidate,
  workshopGenerationDiscards,
  workshopResultAt,
  workshopRunIndex,
  workshopTimelineDocumentId,
} from "../../../apps/web/src/features/canvas/workshopResults.ts";
import { referenceIssue } from "../../../apps/web/src/features/canvas/connectionPolicy.ts";
import { sameNodeData } from "../../../apps/web/src/features/canvas/dataBoundary.ts";

// Canvas Rebase
function makeNode(id: string, extra: Record<string, unknown> = {}, data: Record<string, unknown> = {}): CanvasNode {
  return {
    id,
    type: "image",
    position: { x: 0, y: 0 },
    data: { title: id, prompt: "base", ...data },
    ...extra,
  } as unknown as CanvasNode;
}

function makeDoc(nodes: CanvasNode[], edges: CanvasDocument["edges"] = []): CanvasDocument {
  return {
    id: "proj-1",
    title: "Test",
    nodes,
    edges,
    viewport: { x: 0, y: 0, zoom: 1 },
    settings: {},
  } as unknown as CanvasDocument;
}

test("Canvas Rebase — makeDoc / makeNode", async () => {
  // rebaseCanvasDocument auto-merges disjoint node edits and deletes removed coupling keys on ungroup
  {
    const base = makeDoc([
      makeNode("n1", { parentId: "g1", extent: "parent", position: { x: 10, y: 20 } }, { prompt: "v0" }),
      makeNode("n2", { position: { x: 100, y: 0 } }, { prompt: "v0" }),
    ]);
    const local = makeDoc([
      makeNode("n1", { position: { x: 200, y: 300 } }, { prompt: "v0" }),
      makeNode("n2", { position: { x: 100, y: 0 } }, { prompt: "v0" }),
    ]);
    const remote = makeDoc([
      makeNode("n1", { parentId: "g1", extent: "parent", position: { x: 10, y: 20 } }, { prompt: "v0" }),
      makeNode("n2", { position: { x: 100, y: 0 } }, { prompt: "remote-v1" }),
    ]);

    const result = rebaseCanvasDocument(base, local, remote);
    assert.equal(result.conflicts.length, 0);
    const n1 = result.merged.nodes.find((n) => n.id === "n1") as unknown as Record<string, unknown>;
    const n2 = result.merged.nodes.find((n) => n.id === "n2") as unknown as Record<string, unknown>;
    assert.equal("parentId" in n1, false);
    assert.equal("extent" in n1, false);
    assert.deepEqual(n1.position, { x: 200, y: 300 });
    assert.equal((n2.data as Record<string, unknown>).prompt, "remote-v1");
  }
  // rebaseCanvasDocument performs 3-way edge merge without dropping remote edges
  {
    const e0 = { id: "e0", source: "n1", target: "n2" };
    const eLocal = { id: "eLocal", source: "n1", target: "n3" };
    const eRemote = { id: "eRemote", source: "n2", target: "n3" };
    const nodes = [makeNode("n1"), makeNode("n2"), makeNode("n3")];
    const base = makeDoc(nodes, [e0] as CanvasDocument["edges"]);
    const local = makeDoc(nodes, [e0, eLocal] as CanvasDocument["edges"]);
    const remote = makeDoc(nodes, [e0, eRemote] as CanvasDocument["edges"]);

    const result = rebaseCanvasDocument(base, local, remote);
    assert.equal(result.conflicts.length, 0);
    const edgeIds = result.merged.edges.map((e) => e.id).sort();
    assert.deepEqual(edgeIds, ["e0", "eLocal", "eRemote"]);
  }
  // reference evidence is not an edit during deletion or reference changes
  {
    const s = makeNode("s"), t = makeNode("t");
    const edge = { id: "r", source: "s", target: "t", referenceState: "pending" } as const;
    const used = { ...edge, referenceState: "used" } as const;
    const base = makeDoc([s, t], [edge]);
    const renamed = makeNode("t", {}, { title: "CLI rename" });
    const result = rebaseCanvasDocument(base, makeDoc([s, t]), makeDoc([s, renamed], [used]));
    assert.deepEqual(result.conflicts, []);
    assert.deepEqual(result.merged.edges, []);
    assert.equal(result.merged.nodes[1]!.data.title, "CLI rename");
    const refresh = makeDoc([s, t], [used]);
    assert.deepEqual(rebaseCanvasDocument(base, makeDoc([s]), refresh).conflicts, []);
    const changed = makeDoc([s, makeNode("t", {}, { videoMode: "frames" })], [edge]);
    const update = rebaseCanvasDocument(base, changed, refresh);
    assert.deepEqual(update.conflicts, []);
    assert.deepEqual(update.merged.edges, [used]);
  }
  // incoming video choices never replace an unrelated outgoing edge
  {
    const s = makeNode("s"), t = makeNode("t"), u = makeNode("u");
    const incoming = { id: "in", source: "s", target: "t" };
    const outgoing = { id: "out", source: "t", target: "u" };
    const base = makeDoc([s, t, u], [incoming]);
    const local = makeDoc([s, makeNode("t", {}, { videoMode: "frames" }), u], [incoming]);
    const unrelated = rebaseCanvasDocument(base, local, makeDoc([s, t, u], [incoming, outgoing]));
    assert.deepEqual(unrelated.conflicts, []);
    assert.deepEqual(unrelated.merged.edges, [incoming, outgoing]);
    const conflict = rebaseCanvasDocument(base, local, makeDoc([s, t, u], [outgoing]));
    assert.deepEqual(conflict.conflicts.map((entry) => entry.nodeId), ["t"]);
    assert.deepEqual(resolveNodeConflicts(conflict, { t: "keepMine" }).edges, [outgoing, incoming]);
  }
  // an edge choice preserves the merged node and independent incoming and outgoing links
  {
    const s = makeNode("s"), t = makeNode("t"), u = makeNode("u");
    const edge = { id: "r", source: "s", target: "t", referenceBinding: "follow_current" } as const;
    const pinned = { ...edge, referenceBinding: "pinned" } as const;
    const outgoing = { id: "out", source: "t", target: "u" };
    const incoming = { id: "in", source: "u", target: "t" };
    const base = makeDoc([s, t, u], [edge]);
    const local = makeDoc([s, t, u], [incoming]);
    const target = makeNode("t", { position: { x: 40, y: 30 } }, { title: "CLI rename" });
    const remote = makeDoc([s, target, u], [pinned, outgoing]);
    const rebased = rebaseCanvasDocument(base, local, remote);
    assert.deepEqual(rebased.conflicts.map((entry) => entry.nodeId), ["t"]);
    for (const t of ["keepMine", "takeTheirs"] as const) {
      const checked = await checkConflictChoices({ projectId: base.id, rebased }, { t }, remote);
      assert.deepEqual(checked.conflicts, []);
      assert.deepEqual(checked.merged.nodes[1], target);
      assert.deepEqual(checked.merged.edges, t === "keepMine" ? [outgoing, incoming] : [pinned, outgoing, incoming]);
    }
  }
});

test("Canvas Rebase — rebaseCanvasDocument flags same-group conflicts and resolveNodeConflicts applies per-node choices", async () => {
  // rebaseCanvasDocument flags same-group conflicts and resolveNodeConflicts applies per-node choices
  {
    const base = makeDoc([makeNode("n1", {}, { model: "m0", parameters: { steps: 20 } })]);
    const local = makeDoc([makeNode("n1", {}, { model: "m-local", parameters: { steps: 30 } })]);
    const remote = makeDoc([makeNode("n1", {}, { model: "m-remote", parameters: { steps: 40 } })]);

    const rebased = rebaseCanvasDocument(base, local, remote);
    assert.equal(rebased.conflicts.length, 1);
    assert.deepEqual(rebased.conflicts[0]!.groups, ["model_parameters"]);

    const keepMine = resolveNodeConflicts(rebased, { n1: "keepMine" });
    assert.equal((keepMine.nodes[0]!.data as Record<string, unknown>).model, "m-local");

    const takeTheirs = resolveNodeConflicts(rebased, { n1: "takeTheirs" });
    assert.equal((takeTheirs.nodes[0]!.data as Record<string, unknown>).model, "m-remote");
  }
  // SaveQueue.runWhenIdle serializes async rebase ahead of subsequent saves
  {
    const events: string[] = [];
    const queue = new SaveQueue<string>(async (value) => {
      events.push(`save:${value}`);
      return true;
    });

    let releaseRebase!: () => void;
    const gate = new Promise<void>((resolve) => (releaseRebase = resolve));

    const accepted = queue.runWhenIdle(async () => {
      events.push("rebase:start");
      await gate;
      events.push("rebase:end");
    });
    assert.equal(accepted, true);
    assert.equal(queue.inFlight, true);
    assert.equal(queue.runWhenIdle(() => { events.push("rebase:second"); }), false);

    const savePromise = queue.enqueue("doc-1");
    await new Promise((r) => setTimeout(r, 10));
    assert.deepEqual(events, ["rebase:start"]);

    releaseRebase();
    await savePromise;
    assert.deepEqual(events, ["rebase:start", "rebase:end", "save:doc-1"]);
  }
  // nested settings merge one group at a time and preserve unrelated changes for either choice
  {
    const node = (settings: object, extra = {}) =>
      makeNode("a", extra, { settings: { model: "v1", resolution: "1k", voiceName: "a", ...settings } });
    const result = rebaseCanvasDocument(makeDoc([node({})]),
      makeDoc([node({ model: "v2" }, { locked: true })]),
      makeDoc([node({ resolution: "2k", voiceName: "b" }, { zIndex: 4 })]));
    assert.deepEqual(result.conflicts[0]!.groups, ["model_parameters"]);
    for (const a of ["keepMine", "takeTheirs"] as const) {
      const merged = resolveNodeConflicts(result, { a }).nodes[0]!;
      assert.equal(merged.locked, true);
      assert.equal(merged.zIndex, 4);
      assert.deepEqual(merged.data.settings, a === "keepMine"
        ? { model: "v2", resolution: "1k", voiceName: "b" }
        : { model: "v1", resolution: "2k", voiceName: "b" });
    }
  }
  // edit and deletion conflict in both directions and restore only valid edges
  {
    const origin = makeNode("a"), other = makeNode("b");
    const links = [{ id: "e", source: "a", target: "b" }];
    const base = makeDoc([origin, other], links);
    const edited = makeDoc([makeNode("a", {}, { title: "edited" }), other], links);
    const deleted = { ...makeDoc([other]), hiddenNodes: [origin] };
    for (const [local, remote] of [[edited, deleted], [deleted, edited]] as const) {
      const result = rebaseCanvasDocument(base, local, remote);
      assert.equal(result.conflicts.length, 1);
      for (const a of ["keepMine", "takeTheirs"] as const) {
        const restored = resolveNodeConflicts(result, { a });
        const choice = a === "keepMine" ? local : remote;
        assert.equal(restored.nodes.length, choice.nodes.length);
        assert.deepEqual(restored.edges, choice.edges);
        if (choice === edited) assert.ok(!restored.hiddenNodes?.some((n) => n.id === "a"));
      }
    }
  }
  // moving a parent and editing a relative child position preserves the chosen world point
  {
    const pair = (x: number, child: number) => makeDoc([
      makeNode("g", { position: { x, y: 0 } }),
      makeNode("a", { parentId: "g", position: { x: child, y: 10 } }),
    ]);
    const result = rebaseCanvasDocument(pair(100, 20), pair(100, 25), pair(120, 20));
    assert.deepEqual(result.conflicts[0]!.groups, ["geometry_hierarchy"]);
    assert.equal(resolveNodeConflicts(result, { a: "keepMine" }).nodes[1]!.position.x, 5);
    assert.equal(resolveNodeConflicts(result, { a: "takeTheirs" }).nodes[1]!.position.x, 20);
    const reverse = rebaseCanvasDocument(pair(100, 20), pair(120, 20), pair(100, 25));
    assert.equal(reverse.merged.nodes[1]!.position.x, 5);
    assert.equal(resolveNodeConflicts(reverse, { a: "keepMine" }).nodes[1]!.position.x, 20);
  }
});

test("Canvas Rebase — an unacknowledged replacement matches the server copy of the same asset", () => {
  const placeholder = makeNode("n1", {}, { mediaRole: "generation" });
  const media = {
    backendAssetId: "asset-1", src: "opendirector-asset://proj-1/asset-1", mediaRole: "asset",
    assetState: "ready", byteSize: 122, mimeType: "image/png", media: { width: 64, height: 64 },
  };
  const server = {
    ...media, media: { ...media.media, durationSeconds: undefined }, generationProvenance: { source: "upload" },
  };
  const rebase = (remote: Record<string, unknown>) => rebaseCanvasDocument(
    makeDoc([placeholder]), makeDoc([makeNode("n1", {}, media)]), makeDoc([makeNode("n1", {}, remote)]));

  const same = rebase(server);
  assert.deepEqual(same.conflicts, []);
  assert.deepEqual(same.merged.nodes[0]!.data.generationProvenance, { source: "upload" });

  const other = rebase({ ...server, backendAssetId: "asset-2", src: "opendirector-asset://proj-1/asset-2" });
  assert.deepEqual(other.conflicts.map(({ groups }) => groups), [["media"]]);

  const bound = { ...server, backendAssetId: "asset-0", src: "opendirector-asset://proj-1/asset-0" };
  const groupsFor = (mine: Record<string, unknown>, theirs: Record<string, unknown>) => rebaseCanvasDocument(
    makeDoc([makeNode("n1", {}, bound)]), makeDoc([makeNode("n1", {}, mine)]), makeDoc([makeNode("n1", {}, theirs)]),
  ).conflicts.map(({ groups }) => groups);
  const changed = { ...bound, assetState: "missing" };
  for (const mine of [
    { ...bound, src: "data:image/png;base64,bmV3" },
    { ...bound, src: "blob:http://localhost/new" },
    { ...bound, mediaRole: "generation" },
    { ...bound, text: "edited" },
  ]) assert.deepEqual(groupsFor(mine, changed), [["media"]]);
  assert.deepEqual(groupsFor(media, { ...server, backendAssetId: "asset-2", src: "opendirector-asset://proj-1/asset-2" }), [["media"]]);
  assert.deepEqual(groupsFor(media, server), []);
  assert.deepEqual(groupsFor(media, { ...server, backendAssetId: "asset-2" }), [["media"]]);

  const measured = { ...bound, media: { width: 128, height: 128 } };
  const localOnly = rebaseCanvasDocument(
    makeDoc([makeNode("n1", {}, bound)]), makeDoc([makeNode("n1", {}, measured)]), makeDoc([makeNode("n1", {}, bound)]));
  assert.deepEqual(localOnly.conflicts, []);
  assert.deepEqual(localOnly.merged.nodes[0]!.data.media, measured.media);
});

test("Canvas Rebase — separately valid moves cannot install a cyclic or orphaned group tree", async () => {
  // separately valid moves cannot install a cyclic or orphaned group tree
  {
    const group = (id: string, parentId?: string) => makeNode(id, { type: "group", ...(parentId ? { parentId } : {}) });
    const base = makeDoc([group("a"), group("b")]);
    const left = makeDoc([group("a", "b"), group("b")]);
    const right = makeDoc([group("a"), group("b", "a")]);
    assert.throws(() => rebaseCanvasDocument(base, left, right), /循环|cycle/);
    assert.throws(() => rebaseCanvasDocument(base, left, makeDoc([group("a")])), /父|parent/i);
    const other = makeDoc([group("a"), group("b"), group("c")]);
    const local = makeDoc([group("a", "b"), group("b", "c"), group("c")]);
    const remote = makeDoc([group("a", "c"), group("b", "a"), group("c")]);
    const result = rebaseCanvasDocument(other, local, remote);
    assert.throws(() => resolveNodeConflicts(result, { a: "keepMine", b: "takeTheirs" }), /循环|cycle/);
    assert.deepEqual(resolveNodeConflicts(result, { a: "keepMine", b: "keepMine" }).nodes, local.nodes);
  }
  // idle merge never overtakes a queued save and a failed merge leaves the queue usable
  {
    const queue = new SaveQueue<number>(async () => true);
    const first = queue.enqueue(1);
    assert.equal(queue.runWhenIdle(() => assert.fail()), false);
    await first;
    assert.equal(queue.runWhenIdle(async () => { throw new Error("unavailable"); }), true);
    assert.equal(await queue.wait(), false);
    assert.equal(await queue.enqueue(2), true);
  }
  // a second decision keeps choices on other nodes without borrowing a previous partial receipt
  {
    const titles = (a: string, b: string) => makeDoc([
      makeNode("a", {}, { title: a }), makeNode("b", {}, { title: b }),
    ]);
    const rebased = rebaseCanvasDocument(titles("a", "b"), titles("mine-a", "mine-b"),
      titles("theirs-a", "theirs-b"));
    const latest = titles("third-a", "theirs-b");
    const projectId = latest.id;
    const checked = await checkConflictChoices({ projectId, rebased, partial: Promise.resolve(true) },
      { a: "keepMine", b: "keepMine" }, latest);
    assert.deepEqual(checked.conflicts.map((entry) => entry.nodeId), ["a"]);
    assert.equal(checked.merged.nodes[1]!.data.title, "mine-b");
    for (const partial of [undefined, Promise.resolve(false)]) {
      const result = await checkConflictChoices({ projectId, rebased: checked, partial }, { a: "keepMine" }, latest);
      assert.deepEqual(result.merged.nodes.map((node) => node.data.title), ["mine-a", "mine-b"]);
      assert.equal(result.conflicts.length, 0);
    }
  }
});

// Character Workshop
test("Character Workshop — workshops retain image/video connections before opening, with explicit assembly intent", () => {
  // workshops retain image/video connections before opening, with explicit assembly intent
  {
    const source = createNode("video", undefined, {
      src: "blob:source",
      media: { durationSeconds: 0.8 },
    });
    const image = createNode("image", undefined, { src: "blob:character" });
    const workshop = createNode("character_workshop");
    let doc = { ...createDocument(), nodes: [source, image, workshop] };
    for (const node of [source, image]) {
      assert.equal(referenceIssue(doc, node.id, workshop.id), null);
      doc = applyCommand(doc, {
        type: "add-edge",
        edge: { id: crypto.randomUUID(), source: node.id, target: workshop.id },
      });
    }
    const updated = doc.nodes.find((n) => n.id === workshop.id)!;
    assert.equal(updated.data.workshopSource?.src, "blob:source");
    assert.equal(updated.data.workshopImages?.[0].src, "blob:character");
    assert.ok(doc.edges.every((e) => e.intent === "assembly_input"));
    assert.equal(sameNodeData(workshop.data, updated.data), false);
    doc = applyCommand(doc, {
      type: "remove-edges",
      ids: [doc.edges.find((e) => e.source === source.id)!.id],
    });
    const removed = doc.nodes.find((n) => n.id === workshop.id)!;
    assert.equal(removed.data.workshopSource, undefined);
    assert.equal(removed.data.workshop, undefined);
    assert.equal(removed.data.workshopImages?.length, 1);
  }
  // workshop inputs reject audio/text and the workshop is not a generation reference source
  {
    const workshop = createNode("character_workshop");
    const audio = createNode("audio", undefined, {
      src: "blob:audio",
      media: { durationSeconds: 1 },
    });
    const text = createNode("text", undefined, { text: "hello" });
    const video = createNode("video");
    const doc = { ...createDocument(), nodes: [workshop, audio, text, video] };
    assert.notEqual(referenceIssue(doc, audio.id, workshop.id), null);
    assert.notEqual(referenceIssue(doc, text.id, workshop.id), null);
    assert.notEqual(referenceIssue(doc, workshop.id, video.id), null);
  }
  // workshop playback keeps selected and retained runs independent of later attempts
  {
    const source = { assetId: "src", revision: 1, fingerprint: "original", kind: "video" } as const;
    const segment: WorkshopSegment = {
      id: "s", start: 0, end: 2, intent: "replace", internalCuts: [], bindings: [], adoptedRunId: null,
    };
    const video = (id: string): WorkshopRun => ({
      id, segment, segmentId: segment.id, source, kind: "video", status: "succeeded",
      result: { ...source, assetId: id }, characters: [], modelConfigId: "model", resolution: "480p",
      generationSeconds: 4, previewTime: null, jobId: null, specId: null, prepared: null, raw: null,
      rules: "", modelFingerprint: "", analysisFingerprint: "", requestFingerprint: "",
      analysisFrames: [], analysis: "", prompt: "", error: null,
    });
    const runs: WorkshopRun[] = [
      ...["1", "2", "3", "4", "5"].map(video),
      { ...video("failed"), status: "failed", result: null },
      { ...video("hidden"), candidateHidden: true },
    ];
    const data: CharacterWorkshopData = {
      source, runs, segments: [segment], operations: {}, characters: [], duration: 2, fps: 25,
      width: 832, height: 480, analysisModelId: null, videoModelId: null, imageModelId: null,
      resolution: "480p", rules: "",
    };
    const index = workshopRunIndex(runs);
    assert.equal(index.latestVideo.get("s")?.id, "failed");
    assert.equal(workshopCurrentCandidate(data, segment, index.bySegment.get("s"))?.id, "5");
    assert.equal(workshopCurrentCandidate(data, { ...segment, selectedRunId: "2" }, index.bySegment.get("s"))?.id, "2");
    assert.deepEqual(workshopGenerationDiscards(data, "s").map(({ run }) => run.id), ["1"]);
    const split = { ...segment, id: "new", start: 1, resultClips: [{ start: 1, end: 2, runId: "hidden" }] };
    assert.equal(workshopResultAt(data, split, 1.5, index)?.asset.assetId, "hidden");
  }
});

test("Character Workshop — candidate validity follows the current character reference images", async () => {
  // candidate validity follows the current character reference images
  {
    const source = { assetId: "src", revision: 1, fingerprint: "source", kind: "video" } as const;
    const first = { assetId: "img-a", revision: 1, fingerprint: "a", kind: "image" } as const;
    const replacement = { ...first, assetId: "img-b", fingerprint: "b" };
    const character = {
      id: "character", name: "Target", images: [first], mainImageId: "img-a",
    } as const;
    const binding = {
      id: "binding", label: "A", characterId: "character",
      anchors: [{
        id: "anchor", time: 0, decodedTime: 0, frame: first,
        x: 0.1, y: 0.1, width: 0.5, height: 0.8,
      }],
    };
    const segment: WorkshopSegment = {
      id: "segment", start: 0, end: 2, intent: "replace", internalCuts: [],
      bindings: [binding], adoptedRunId: null,
    };
    const run: WorkshopRun = {
      id: "run", segment, segmentId: segment.id, source, kind: "video", status: "succeeded",
      result: { ...source, assetId: "result" }, characters: [character], modelConfigId: "model",
      resolution: "480p", generationSeconds: 4, previewTime: null, jobId: null, specId: null,
      prepared: null, raw: null, rules: "", modelFingerprint: "", analysisFingerprint: "",
      requestFingerprint: "", analysisFrames: [], analysis: "", prompt: "", error: null,
    };
    const written = { ...run, prompt: "First reference" };
    const data = { source, characters: [character], runs: [written] };
    assert.equal(matchingPrompt(data, segment), written);
    assert.equal(matchingPrompt({ ...data, characters: [{ ...character, images: [replacement] }] }, segment), undefined);
    assert.equal(matchingPrompt({ ...data, source: { ...source, revision: 2 } }, segment), undefined);
    assert.equal(matchingPrompt({ ...data, characters: [character, { ...character, id: "unbound" }] }, segment), written);
    assert.equal(isWorkshopVideoCandidate(run, segment, source, [character]), true);
    assert.equal(isWorkshopVideoPreview(run, segment, source, [character]), true);
    assert.equal(isWorkshopVideoCandidate(run, segment, source, [
      { ...character, images: [replacement], mainImageId: "img-b" },
    ]), false);
    assert.equal(isWorkshopVideoPreview(run, segment, source, [
      { ...character, images: [replacement], mainImageId: "img-b" },
    ]), false);
    assert.equal(isWorkshopVideoPreview(run, {
      ...segment, bindings: [binding, { ...binding, id: "second", label: "B" }],
    }, source, [character]), true);
    assert.equal(isWorkshopVideoCandidate(run, {
      ...segment, bindings: [binding, { ...binding, id: "second", label: "B" }],
    }, source, [character]), false);
  }
  // workshop timeline identities derive from the exact operation and download namespace
  {
    assert.equal(await workshopTimelineDocumentId("export", "00000000-0000-0000-0000-000000000001"),
      "7c856086-2fdd-5937-ab03-be4e19d35aae");
    assert.equal(await workshopTimelineDocumentId("download", "00000000-0000-0000-0000-000000000002"),
      "5e18f2f2-5b45-5370-a05a-6d8a412dd1e6");
  }
});
