import { exportTimeline, importTimeline } from "../../../apps/web/src/features/timeline/timeline.ts";
import { exportTimelineFcpxml, exportTimelinePackage } from "../../../apps/web/src/features/timeline/timelineExport.ts";
import { readZip } from "../../../apps/web/src/features/library/zipArchive.ts";
import assert from "node:assert/strict";
import test from "node:test";
import {
  assetSource,
  linkedImportSource,
} from "../../../apps/web/src/backend/assetSource.ts";
import {
  buildFormalTimelineSnapshot,
  collectTimelineDependencies,
  hasUnresolvedStagedReferences,
  prepareTimelineSubmission,
  resolveStagedImportInTimeline,
  resolveStagedImportInTimelineHistory,
  resolveTimelineProjectId,
} from "../../../apps/web/src/features/timeline/linkedTimelineDraft.ts";
import type { Asset } from "../../../apps/web/src/contracts/generated.ts";
import type { CanvasResource, TimelineData } from "../../../apps/web/src/features/providers/model.ts";

const makeLinkedAsset = (id: string, name: string): Asset =>
  ({
    id,
    name,
    storage: { kind: "linked" },
  }) as unknown as Asset;

const makeTimeline = (
  clipResources: CanvasResource[],
  importedAssets: CanvasResource[] = [],
): TimelineData => ({
  fps: 30,
  width: 1920,
  height: 1080,
  importedAssets,
  tracks: [
    {
      id: "visual",
      kind: "visual",
      title: "V1",
      muted: false,
      clips: clipResources.map((res, idx) => ({
        id: `clip-${idx}`,
        resource: res,
        inPoint: 0,
        outPoint: 2,
        speed: 1,
        volume: 1,
        muted: false,
      })),
    },
  ],
});

test("D1.2 timeline dependency check uses only actual track clip dependencies (3-row matrix)", async () => {
  const projectId = "proj-1";
  const assetA: CanvasResource = {
    id: "res-a",
    assetId: "asset-a",
    kind: "video",
    title: "A.mp4",
    src: assetSource(projectId, "asset-a"),
  };
  const assetB: CanvasResource = {
    id: "res-b",
    assetId: "asset-b",
    kind: "video",
    title: "B.mp4",
    src: assetSource(projectId, "asset-b"),
  };
  const assetBMetaOnly: CanvasResource = {
    id: "res-b-meta",
    assetId: "asset-b",
    kind: "video",
    title: "B.mp4",
  };
  const projectAssets = [
    makeLinkedAsset("asset-a", "A.mp4"),
    makeLinkedAsset("asset-b", "B.mp4"),
  ];
  const checkReadiness = async (assetIds: string[]) => ({
    overall: assetIds.includes("asset-b") ? ("failed" as const) : ("ready" as const),
    ready: !assetIds.includes("asset-b"),
    assets: [],
    imports: [],
  });

  // Row 1: canvas=[A, B], project=[], track=[A] -> checks ONLY A -> passes
  const tl1 = makeTimeline([assetA]);
  const pid1 = resolveTimelineProjectId(undefined, tl1, [assetA, assetB], []);
  assert.equal(pid1, projectId);
  const res1 = await prepareTimelineSubmission({
    timeline: tl1,
    projectId: pid1,
    projectAssets,
    checkReadiness,
  });
  assert.equal(res1.status, "ready");
  assert.deepEqual(res1.assetIds, ["asset-a"]);

  // Row 2: canvas=[A], project=[B], track=[B] -> checks ONLY B -> blocked
  const tl2 = makeTimeline([assetB]);
  const pid2 = resolveTimelineProjectId(undefined, tl2, [assetA], [assetB]);
  assert.equal(pid2, projectId);
  const res2 = await prepareTimelineSubmission({
    timeline: tl2,
    projectId: pid2,
    projectAssets,
    checkReadiness,
  });
  assert.equal(res2.status, "blocked");
  assert.deepEqual(res2.assetIds, ["asset-b"]);

  // Row 3: canvas=[], project=[B metadata only without src], track=[B] -> explicit projectId resolves -> blocked
  const tl3 = makeTimeline([assetBMetaOnly]);
  const pid3 = resolveTimelineProjectId(projectId, tl3, [], [assetBMetaOnly]);
  assert.equal(pid3, projectId);
  const res3 = await prepareTimelineSubmission({
    timeline: tl3,
    projectId: pid3,
    projectAssets,
    checkReadiness,
  });
  assert.equal(res3.status, "blocked");
  assert.deepEqual(res3.assetIds, ["asset-b"]);
});

test("architecture 4.1.1 A/B/C lifecycle: formal snapshot, undo restore, and in-place resolution", async () => {
  const projectId = "proj-1";
  const resA: CanvasResource = {
    id: "rA",
    assetId: "asset-a",
    kind: "video",
    title: "A.mp4",
    src: assetSource(projectId, "asset-a"),
  };
  const resB: CanvasResource = {
    id: "rB",
    assetId: "asset-b",
    kind: "video",
    title: "B.mp4",
    src: assetSource(projectId, "asset-b"),
  };
  const resCStaged: CanvasResource = {
    id: "staged:imp-c",
    stagedImportId: "imp-c",
    kind: "video",
    title: "C.mp4",
    src: linkedImportSource(projectId, "imp-c"),
  };

  // State after deleting C's last clip: A on track, B library-only, C hashing library-only
  const sessionWithCClip = makeTimeline([resA, resCStaged], [resB, resCStaged]);
  const sessionAfterDeleteC = makeTimeline([resA], [resB, resCStaged]);

  const built = buildFormalTimelineSnapshot(sessionAfterDeleteC);
  assert.deepEqual(built.clipAssetIds, ["asset-a"]);
  assert.deepEqual(built.clipImportIds, []);
  assert.deepEqual(built.sessionOnlyImportIds, ["imp-c"]);
  // Formal snapshot keeps B, excludes C from importedAssets, leaves session untouched
  assert.deepEqual(built.formal.importedAssets?.map((r) => r.id), ["rB"]);
  assert.deepEqual(sessionAfterDeleteC.importedAssets?.map((r) => r.id), ["rB", "staged:imp-c"]);

  // Undo restores C's clip -> readiness must block C
  assert.deepEqual(collectTimelineDependencies(sessionWithCClip), {
    assetIds: ["asset-a"],
    importIds: ["imp-c"],
  });

  // C finishes registration -> in-place resolve across draft + undo history without adding undo entry
  const resolvedPresent = resolveStagedImportInTimeline(
    sessionWithCClip,
    "imp-c",
    "asset-c",
    projectId,
  );
  const resolvedHistory = resolveStagedImportInTimelineHistory(
    [sessionAfterDeleteC],
    "imp-c",
    "asset-c",
    projectId,
  );
  assert.equal(resolvedPresent.tracks[0].clips[1].resource.assetId, "asset-c");
  assert.equal(resolvedPresent.tracks[0].clips[1].resource.stagedImportId, undefined);
  assert.equal(resolvedPresent.tracks[0].clips[1].inPoint, 0);
  assert.equal(resolvedPresent.tracks[0].clips[1].outPoint, 2);
  assert.equal(resolvedHistory[0].importedAssets?.[1].assetId, "asset-c");
});

test("F2 reproduction: readiness returning registered resolves formalSnapshot, re-verifies formal assets, and blocks missing projectId or stale races", async () => {
  const projectId = "proj-1";
  const stagedClip: CanvasResource = {
    id: "staged:imp-1",
    stagedImportId: "imp-1",
    kind: "video",
    title: "Staged.mp4",
    src: linkedImportSource(projectId, "imp-1"),
  };
  const tl = makeTimeline([stagedClip], [stagedClip]);

  // 1. Missing projectId with staged clip MUST block, never return ready.
  const noProject = await prepareTimelineSubmission({
    timeline: tl,
    projectId: undefined,
    checkReadiness: async () => {
      throw new Error("should not be called");
    },
  });
  assert.equal(noProject.status, "blocked");

  // 2. Readiness receipt returns registered BEFORE polling resolved the draft:
  // must resolve imp-1 -> asset-1 in formalSnapshot AND re-verify ["asset-1"]!
  const calls: Array<{ assetIds: string[]; importIds: string[] }> = [];
  const resRegistered = await prepareTimelineSubmission({
    timeline: tl,
    projectId,
    projectAssets: [],
    checkReadiness: async (assetIds, importIds) => {
      calls.push({ assetIds, importIds });
      if (calls.length === 1) {
        return {
          overall: "ready",
          ready: true,
          assets: [],
          imports: [
            {
              importId: "imp-1",
              projectId,
              grantId: "g1",
              relativePath: "Staged.mp4",
              status: "registered",
              assetId: "asset-1",
            },
          ],
        };
      }
      return {
        overall: "ready",
        ready: true,
        assets: [
          {
            assetId: "asset-1",
            name: "Staged.mp4",
            kind: "video",
            availability: "online",
          },
        ],
        imports: [],
      };
    },
  });
  assert.equal(resRegistered.status, "ready");
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[0], { assetIds: [], importIds: ["imp-1"] });
  assert.deepEqual(calls[1], { assetIds: ["asset-1"], importIds: [] });
  assert.equal(resRegistered.formalSnapshot.tracks[0].clips[0].resource.assetId, "asset-1");
  assert.equal(resRegistered.formalSnapshot.tracks[0].clips[0].resource.stagedImportId, undefined);
  assert.equal(
    resRegistered.formalSnapshot.tracks[0].clips[0].resource.src,
    assetSource(projectId, "asset-1"),
  );
  assert.equal(resRegistered.formalSnapshot.importedAssets?.[0].assetId, "asset-1");

  // 3. Resolved formal asset turns out to be offline on second verification -> blocked, yet resolvedImports is returned.
  let secondStage = 0;
  const resSecondFailed = await prepareTimelineSubmission({
    timeline: tl,
    projectId,
    projectAssets: [],
    checkReadiness: async () => {
      secondStage += 1;
      if (secondStage === 1) {
        return {
          overall: "ready",
          ready: true,
          assets: [],
          imports: [
            {
              importId: "imp-1",
              projectId,
              grantId: "g1",
              relativePath: "Staged.mp4",
              status: "registered",
              assetId: "asset-1",
            },
          ],
        };
      }
      return {
        overall: "failed",
        ready: false,
        assets: [
          {
            assetId: "asset-1",
            name: "Staged.mp4",
            kind: "video",
            availability: "offline",
          },
        ],
        imports: [],
      };
    },
  });
  assert.equal(resSecondFailed.status, "blocked");
  assert.deepEqual(resSecondFailed.assetIds, ["asset-1"]);
  assert.deepEqual(resSecondFailed.importIds, []);
  assert.equal(resSecondFailed.formalSnapshot.tracks[0].clips[0].resource.assetId, "asset-1");

  // 4. Receipt claims ready:true but registered import is missing assetId -> must block!
  const missingAssetId = await prepareTimelineSubmission({
    timeline: tl,
    projectId,
    projectAssets: [],
    checkReadiness: async () => ({
      overall: "ready",
      ready: true,
      assets: [],
      imports: [
        {
          importId: "imp-1",
          projectId,
          grantId: "g1",
          relativePath: "Staged.mp4",
          status: "registered",
          assetId: null,
        },
      ],
    }),
  });
  assert.equal(missingAssetId.status, "blocked");
  assert.equal(hasUnresolvedStagedReferences(missingAssetId.formalSnapshot), true);

  // 5. Cancellation / stale race using controllable Promise (no fixed sleep)
  let resolveSlow!: (v: Awaited<ReturnType<Parameters<typeof prepareTimelineSubmission>[0]["checkReadiness"]>>) => void;
  let stale = false;
  const slowPromise = prepareTimelineSubmission({
    timeline: tl,
    projectId,
    projectAssets: [],
    isStale: () => stale,
    checkReadiness: () =>
      new Promise((resolve) => {
        resolveSlow = resolve;
      }),
  });
  stale = true;
  resolveSlow({
    overall: "ready",
    ready: true,
    assets: [],
    imports: [
      {
        importId: "imp-1",
        projectId,
        grantId: "g1",
        relativePath: "Staged.mp4",
        status: "registered",
        assetId: "asset-1",
      },
    ],
  });
  const cancelled = await slowPromise;
  assert.equal(cancelled.status, "cancelled");

  // 6. Unused staged library import is excluded from formalSnapshot, and idempotent double sync preserves references
  const assetReady: CanvasResource = {
    id: "r-ok",
    assetId: "asset-ok",
    kind: "video",
    title: "OK.mp4",
    src: assetSource(projectId, "asset-ok"),
  };
  const tlUnusedStaged = makeTimeline([assetReady], [assetReady, stagedClip]);
  const resUnused = await prepareTimelineSubmission({
    timeline: tlUnusedStaged,
    projectId,
    projectAssets: [makeLinkedAsset("asset-ok", "OK.mp4")],
    checkReadiness: async () => ({
      overall: "ready",
      ready: true,
      assets: [{ assetId: "asset-ok", name: "OK.mp4", kind: "video", availability: "online" }],
      imports: [],
    }),
  });
  assert.equal(resUnused.status, "ready");
  assert.deepEqual(resUnused.sessionOnlyImportIds, ["imp-1"]);
  assert.equal(hasUnresolvedStagedReferences(resUnused.formalSnapshot), false);

  const syncedOnce = resolveStagedImportInTimeline(tl, "imp-1", "asset-1", projectId);
  const syncedTwice = resolveStagedImportInTimeline(syncedOnce, "imp-1", "asset-1", projectId);
  assert.equal(syncedTwice, syncedOnce);
});

test("timeline JSON exchanges A and B without session-only C, and undo cannot export staged clips", async () => {
  const a: CanvasResource = { id: "A", title: "A.mp4", kind: "video", durationSeconds: 4, src: assetSource("p", "a") };
  const b = { ...a, id: "B", title: "B.mp4", src: assetSource("p", "b") };
  const c = { ...a, id: "C", title: "C.mp4", stagedImportId: "pending", src: linkedImportSource("p", "pending") };
  const history = [makeTimeline([a, c], [b, c])];
  const draft = makeTimeline([a], [b, c]);
  const before = structuredClone(draft);
  const json = exportTimeline(draft, "A and B");
  assert.doesNotMatch(json, /opendirector-import:|stagedImportId|C\.mp4/);
  const restored = importTimeline(json);
  assert.equal(restored.tracks[0]!.clips[0]!.resource.id, "A");
  assert.deepEqual(restored.importedAssets?.map(item => item.id), ["B"]);
  assert.deepEqual(draft, before);
  assert.throws(() => exportTimeline(history.pop()!, "undo"));
  assert.throws(() => exportTimeline(makeTimeline([{ ...c, stagedImportId: undefined }]), "URI only"));
  assert.throws(() => exportTimeline(makeTimeline([{ ...a, stagedImportId: "pending" }]), "id only"));
  const xml = exportTimelineFcpxml(draft, "example");
  assert.doesNotMatch(xml, /opendirector-import:|stagedImportId|C\.mp4/);
  assert.throws(() => exportTimelineFcpxml(makeTimeline([c], [b, c]), "staged clip"));
  const readAssets: string[] = [];
  const zip = await exportTimelinePackage(draft, "example", new AbortController().signal,
    () => {}, async (res) => {
      readAssets.push(res.id);
      return new Blob(["test"]);
    });
  assert.deepEqual(readAssets, ["B", "A"]);
  for (const bytes of (await readZip(zip)).values())
    assert.doesNotMatch(new TextDecoder().decode(bytes), /opendirector-import:|stagedImportId|C\.mp4/);
});

test("registered timeline JSON never carries an import handle or a preview capability", () => {
  const staged: CanvasResource = {
    id: "staged:pending", stagedImportId: "pending", src: linkedImportSource("p", "pending"),
    title: "clip.mp4", kind: "video", durationSeconds: 4,
  };
  const resolved = resolveStagedImportInTimeline(makeTimeline([staged], [staged]), "pending", "saved", "p");
  const json = exportTimeline(resolved, "registered");
  assert.doesNotMatch(json, /pending|staged:|stagedImportId|opendirector-import:/);
  const again = importTimeline(json);
  assert.equal(again.tracks[0]!.clips[0]!.resource.assetId, "saved");
  for (const src of ["/api/creation/projects/p/linked-media/imports/i/content", "/media?stream_token=value"]) {
    again.tracks[0]!.clips[0]!.resource.src = src;
    assert.throws(() => exportTimeline(again, "private preview"));
  }
});
