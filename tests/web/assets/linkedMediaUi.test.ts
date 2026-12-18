import assert from "node:assert/strict";
import test from "node:test";
import {
  assetSource,
  linkedImportSource,
  parseAssetSource,
  parseLinkedImportSource,
} from "../../../apps/web/src/backend/assetSource.ts";
import {
  assertPickerGrants,
  collectGenerationLinkedDependencies,
  evaluateGenerationReadiness,
  evaluateReadinessGate,
  hasActiveLinkedImports,
  hasPendingLinkedMedia,
  indexAvailabilityByAssetId,
  linkedStatusKey,
  partitionReadinessItems,
  summarizeArchivePreflight,
} from "../../../apps/web/src/features/library/linkedMediaState.ts";
import type { Asset } from "../../../apps/web/src/contracts/generated.ts";
import type { CanvasNode } from "../../../apps/web/src/features/providers/model.ts";
import type { LinkedReadinessResponse } from "../../../apps/web/src/backend/creationClient.ts";

test("linkedMediaUi helpers: round-trips assetSource and linkedImportSource URIs", () => {
  const assetUri = assetSource("proj-1", "asset-1");
  assert.deepEqual(parseAssetSource(assetUri), {
    projectId: "proj-1",
    assetId: "asset-1",
  });
  assert.equal(parseLinkedImportSource(assetUri), undefined);

  const impUri = linkedImportSource("proj-1", "imp-1");
  assert.deepEqual(parseLinkedImportSource(impUri), {
    projectId: "proj-1",
    importId: "imp-1",
  });
  assert.equal(parseAssetSource(impUri), undefined);
});

test("linkedMediaUi helpers: enforces D1.2 readiness gate priority", () => {
  assert.deepEqual(evaluateReadinessGate(null, true), {
    canSubmit: false,
    hideSubmit: false,
    disableSubmit: true,
    status: "checking",
  });

  const failedAndPending: LinkedReadinessResponse = {
    overall: "failed",
    ready: false,
    assets: [
      {
        assetId: "a1",
        name: "missing.mp4",
        kind: "video",
        availability: "offline",
        errorCode: "source_offline",
      },
      {
        assetId: "a2",
        name: "verifying.mp4",
        kind: "video",
        availability: "verifying",
      },
    ],
    imports: [],
  };
  assert.deepEqual(evaluateReadinessGate(failedAndPending, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  const pendingOnly: LinkedReadinessResponse = {
    overall: "pending",
    ready: false,
    assets: [
      {
        assetId: "a2",
        name: "verifying.mp4",
        kind: "video",
        availability: "verifying",
      },
    ],
    imports: [],
  };
  assert.deepEqual(evaluateReadinessGate(pendingOnly, false), {
    canSubmit: false,
    hideSubmit: false,
    disableSubmit: true,
    status: "pending",
  });

  const ready: LinkedReadinessResponse = {
    overall: "ready",
    ready: true,
    assets: [
      {
        assetId: "a1",
        name: "ok.mp4",
        kind: "video",
        availability: "online",
      },
    ],
    imports: [],
  };
  assert.deepEqual(evaluateReadinessGate(ready, false), {
    canSubmit: true,
    hideSubmit: false,
    disableSubmit: false,
    status: "ready",
  });
});

test("linkedMediaUi helpers: detects active imports and indexes availability", () => {
  assert.equal(
    hasActiveLinkedImports([
      {
        importId: "i1",
        projectId: "p1",
        grantId: "g1",
        relativePath: "a.mp4",
        status: "registered",
      },
      {
        importId: "i2",
        projectId: "p1",
        grantId: "g1",
        relativePath: "b.mp4",
        status: "hashing",
      },
    ]),
    true,
  );

  assert.equal(
    hasActiveLinkedImports([
      {
        importId: "i1",
        projectId: "p1",
        grantId: "g1",
        relativePath: "a.mp4",
        status: "failed",
      },
    ]),
    false,
  );

  const indexed = indexAvailabilityByAssetId([
    {
      assetId: "a1",
      name: "a.mp4",
      kind: "video",
      availability: "online",
    },
  ]);
  assert.equal(indexed.a1?.availability, "online");
});

test("D1.2 generation readiness gate checks only linked incoming dependencies", async () => {
  const incoming = [
    {
      id: "n1",
      type: "video",
      position: { x: 0, y: 0 },
      data: { kind: "video", title: "Linked", prompt: "", src: "opendirector-asset://p1/a-linked", backendAssetId: "a-linked" },
    },
    {
      id: "n2",
      type: "image",
      position: { x: 0, y: 0 },
      data: { kind: "image", title: "Managed", prompt: "", src: "opendirector-asset://p1/a-managed", backendAssetId: "a-managed" },
    },
  ] as unknown as CanvasNode[];
  const assets = [
    {
      id: "a-linked",
      storage: { kind: "linked" },
    },
    {
      id: "a-managed",
      storage: { kind: "managed", path: "assets/a-managed" },
    },
  ] as unknown as Asset[];

  const deps = collectGenerationLinkedDependencies(incoming, assets);
  assert.deepEqual(deps, { assetIds: ["a-linked"], importIds: [] });

  const blocked = await evaluateGenerationReadiness({
    incoming,
    projectAssets: assets,
    checkReadiness: async (assetIds, importIds) => {
      assert.deepEqual(assetIds, ["a-linked"]);
      assert.deepEqual(importIds, []);
      return {
        overall: "failed",
        ready: false,
        assets: [{ assetId: "a-linked", name: "l.mp4", kind: "video", availability: "offline" }],
        imports: [],
      };
    },
  });
  assert.equal(evaluateGenerationReadiness({
    incoming: [incoming[1]!], projectAssets: assets,
    checkReadiness: async () => assert.fail("managed-only submissions need no check"),
  }), null);
  assert.ok(blocked);
  assert.equal(blocked.ready, false);
  assert.deepEqual(blocked.assetIds, ["a-linked"]);
});

test("F3 reproduction: backend verifying/unauthorized/interrupted/ready/unknown readiness states", () => {
  // 1. Backend returns availability: "verifying" (NOT "unverified") -> must be pending, Submit visible & disabled.
  const verifyingReport = {
    overall: "pending",
    ready: false,
    assets: [
      {
        assetId: "a-verifying",
        name: "large.mp4",
        kind: "video",
        availability: "verifying" as LinkedReadinessResponse["assets"][number]["availability"],
      },
    ],
    imports: [],
  } as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(verifyingReport, false), {
    canSubmit: false,
    hideSubmit: false,
    disableSubmit: true,
    status: "pending",
  });

  // 2. Backend returns availability: "unauthorized" -> must be failed, Submit hidden.
  const unauthorizedReport = {
    overall: "failed",
    ready: false,
    assets: [
      {
        assetId: "a-unauth",
        name: "locked.mp4",
        kind: "video",
        availability: "unauthorized" as LinkedReadinessResponse["assets"][number]["availability"],
      },
    ],
    imports: [],
  } as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(unauthorizedReport, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  // 3. Backend returns import status: "interrupted" -> must be failed, Submit hidden.
  const interruptedImport = {
    overall: "failed",
    ready: false,
    assets: [],
    imports: [
      {
        importId: "i-int",
        projectId: "p1",
        grantId: "g1",
        relativePath: "clip.mp4",
        status: "interrupted" as LinkedReadinessResponse["imports"][number]["status"],
      },
    ],
  } as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(interruptedImport, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  // 4. Staged import with status: "ready" is pre-registration -> stays pending, never canSubmit.
  const preRegistrationReady: LinkedReadinessResponse = {
    overall: "pending",
    ready: false,
    assets: [],
    imports: [
      {
        importId: "i-ready",
        projectId: "p1",
        grantId: "g1",
        relativePath: "clip.mp4",
        status: "ready",
      },
    ],
  };
  assert.deepEqual(evaluateReadinessGate(preRegistrationReady, false), {
    canSubmit: false,
    hideSubmit: false,
    disableSubmit: true,
    status: "pending",
  });

  // 5. Unknown asset availability or unknown import status -> fail closed (hideSubmit: true).
  const unknownAsset = {
    overall: "ready",
    ready: true,
    assets: [
      {
        assetId: "a-unk",
        name: "x.mp4",
        kind: "video",
        availability: "mystery_state" as LinkedReadinessResponse["assets"][number]["availability"],
      },
    ],
    imports: [],
  } as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(unknownAsset, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  const unknownImport = {
    overall: "ready",
    ready: true,
    assets: [],
    imports: [
      {
        importId: "i-unk",
        projectId: "p1",
        grantId: "g1",
        relativePath: "x.mp4",
        status: "weird_status" as LinkedReadinessResponse["imports"][number]["status"],
      },
    ],
  } as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(unknownImport, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  // 6. Mixed offline + verifying -> failed takes priority over pending.
  const mixed = {
    overall: "failed",
    ready: false,
    assets: [
      {
        assetId: "a1",
        name: "offline.mp4",
        kind: "video",
        availability: "offline",
      },
      {
        assetId: "a2",
        name: "verifying.mp4",
        kind: "video",
        availability: "verifying",
      },
    ],
    imports: [],
  } as unknown as LinkedReadinessResponse;
  assert.deepEqual(evaluateReadinessGate(mixed, false), {
    canSubmit: false,
    hideSubmit: true,
    disableSubmit: true,
    status: "failed",
  });

  // 7. verifying -> online flips to ready; verifying -> changed flips to failed.
  assert.equal(
    evaluateReadinessGate(
      {
        overall: "ready",
        ready: true,
        assets: [{ assetId: "a1", name: "v.mp4", kind: "video", availability: "online" }],
        imports: [],
      },
      false,
    ).canSubmit,
    true,
  );
  assert.equal(
    evaluateReadinessGate(
      {
        overall: "failed",
        ready: false,
        assets: [{ assetId: "a1", name: "v.mp4", kind: "video", availability: "changed" }],
        imports: [],
      },
      false,
    ).status,
    "failed",
  );

  // 8. hasPendingLinkedMedia & partitionReadinessItems
  assert.equal(
    hasPendingLinkedMedia([], {
      a1: { assetId: "a1", name: "v.mp4", kind: "video", availability: "verifying" },
    }),
    true,
  );
  assert.equal(
    hasPendingLinkedMedia(
      [{ importId: "i1", projectId: "p1", grantId: "g1", relativePath: "x.mp4", status: "ready" }],
      {},
    ),
    true,
  );
  assert.equal(
    hasPendingLinkedMedia(
      [{ importId: "i1", projectId: "p1", grantId: "g1", relativePath: "x.mp4", status: "interrupted" }],
      { a1: { assetId: "a1", name: "v.mp4", kind: "video", availability: "online" } },
    ),
    false,
  );
  const partitioned = partitionReadinessItems(mixed);
  assert.equal(partitioned.failedAssets.length, 1);
  assert.equal(partitioned.pendingAssets.length, 1);
});

test("archive preflight summary detects offline/changed/active imports and picker surfaces errors", () => {
  const blocked = summarizeArchivePreflight({
    offlineAssets: [
      { assetId: "a1", name: "off.mp4", kind: "video", availability: "offline" },
    ],
    accessDeniedAssets: [],
    changedAssets: [
      { assetId: "a2", name: "chg.mp4", kind: "video", availability: "changed" },
    ],
    unboundAssets: [],
    unauthorizedAssets: [],
    verifyingAssets: [],
    activeImports: [],
  });
  assert.equal(blocked.blocked, true);
  assert.equal(blocked.unavailableAssets.length, 2);

  const clear = summarizeArchivePreflight({
    offlineAssets: [],
    accessDeniedAssets: [],
    changedAssets: [],
    unboundAssets: [],
    unauthorizedAssets: [],
    verifyingAssets: [],
    activeImports: [],
  });
  assert.equal(clear.blocked, false);

  assert.equal(assertPickerGrants({ canceled: true, grants: [] }), null);
  assert.throws(
    () =>
      assertPickerGrants({
        canceled: false,
        grants: [],
        error: "System drive root is not allowed.",
      }),
    /System drive root/,
  );
  assert.deepEqual(
    assertPickerGrants({ canceled: false, grants: [{ grantId: "g1" }] }),
    [{ grantId: "g1" }],
  );
});

test("linked media uses the same translation key for each availability and a safe fallback", () => {
  for (const state of ["online", "verifying", "offline", "unbound", "unauthorized", "access_denied", "changed"]) {
    assert.equal(linkedStatusKey(state), "linkedMedia.status." + state);
  }
  assert.equal(linkedStatusKey("future"), "linkedMedia.status.unknown");
  assert.equal(linkedStatusKey("constructor"), "linkedMedia.status.unknown");
});
