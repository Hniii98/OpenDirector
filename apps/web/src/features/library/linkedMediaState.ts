import type { MessageKey } from "../../i18n/types.ts";
import { useCallback, useState, useSyncExternalStore } from "react";
import type { Asset } from "../../contracts/generated.ts";
import { parseAssetSource, parseLinkedImportSource } from "../../backend/assetSource.ts";
import { subjectResources } from "../canvas/dataBoundary.ts";
import type { CanvasNode } from "../providers/model.ts";
import {
  creationClient,
  type LinkedAssetAvailability,
  type LinkedArchivePreflightReport,
  type LinkedReplaceAdoptScope,
  type LinkedReplacePreview,
  type LinkedImportRecord,
  type LinkedReadinessResponse,
} from "../../backend/creationClient.ts";

const LINKED_STATUS_KEYS = {
  online: "linkedMedia.status.online",
  verifying: "linkedMedia.status.verifying",
  offline: "linkedMedia.status.offline",
  unbound: "linkedMedia.status.unbound",
  unauthorized: "linkedMedia.status.unauthorized",
  access_denied: "linkedMedia.status.access_denied",
  changed: "linkedMedia.status.changed",
} as const satisfies Record<LinkedAssetAvailability["availability"], MessageKey>;

export function linkedStatusKey(availability: string): MessageKey {
  return Object.hasOwn(LINKED_STATUS_KEYS, availability)
    ? LINKED_STATUS_KEYS[availability as keyof typeof LINKED_STATUS_KEYS]
    : "linkedMedia.status.unknown";
}

export type ReadinessGateDecision = {
  canSubmit: boolean;
  hideSubmit: boolean;
  disableSubmit: boolean;
  status: "idle" | "checking" | "ready" | "pending" | "failed";
};

export type ReadinessItemClassification = "ready" | "pending" | "failed";

/** Single source of truth for classifying backend LinkedAssetAvailability values.
 * Unknown values fail closed as "failed". */
export function classifyAssetAvailability(
  availability: string | null | undefined,
): ReadinessItemClassification {
  if (availability === "online") return "ready";
  if (availability === "verifying") return "pending";
  return "failed";
}

/** Single source of truth for classifying backend LinkedImportRecord.status values.
 * Staged "ready" means hashing finished and registration is still pending.
 * Unknown values fail closed as "failed". */
export function classifyImportStatus(
  status: string | null | undefined,
): ReadinessItemClassification {
  if (status === "registered") return "ready";
  if (
    status === "probing" ||
    status === "hashing" ||
    status === "ready" ||
    status === "committing"
  ) {
    return "pending";
  }
  return "failed";
}

export function partitionReadinessItems(
  report: LinkedReadinessResponse | null,
): {
  failedAssets: LinkedAssetAvailability[];
  pendingAssets: LinkedAssetAvailability[];
  failedImports: LinkedImportRecord[];
  pendingImports: LinkedImportRecord[];
} {
  if (!report) {
    return {
      failedAssets: [],
      pendingAssets: [],
      failedImports: [],
      pendingImports: [],
    };
  }
  const failedAssets: LinkedAssetAvailability[] = [];
  const pendingAssets: LinkedAssetAvailability[] = [];
  for (const asset of report.assets) {
    const cls = classifyAssetAvailability(asset.availability);
    if (cls === "failed") failedAssets.push(asset);
    else if (cls === "pending") pendingAssets.push(asset);
  }
  const failedImports: LinkedImportRecord[] = [];
  const pendingImports: LinkedImportRecord[] = [];
  for (const imp of report.imports) {
    const cls = classifyImportStatus(imp.status);
    if (cls === "failed") failedImports.push(imp);
    else if (cls === "pending") pendingImports.push(imp);
  }
  return { failedAssets, pendingAssets, failedImports, pendingImports };
}

/** D1.2 decision rules:
 * - Failures (including unknown states) hide Submit and take priority over verifying.
 * - Verifying/pending (including pre-registration staged `ready`) disables Submit.
 * - Never auto-submits when flipping to ready.
 */
export function evaluateReadinessGate(
  report: LinkedReadinessResponse | null,
  checking: boolean,
): ReadinessGateDecision {
  if (!report) {
    return {
      canSubmit: false,
      hideSubmit: false,
      disableSubmit: true,
      status: checking ? "checking" : "idle",
    };
  }
  const { failedAssets, pendingAssets, failedImports, pendingImports } =
    partitionReadinessItems(report);
  if (
    report.overall === "failed" ||
    failedAssets.length > 0 ||
    failedImports.length > 0
  ) {
    return {
      canSubmit: false,
      hideSubmit: true,
      disableSubmit: true,
      status: "failed",
    };
  }
  if (
    report.overall === "pending" ||
    !report.ready ||
    pendingAssets.length > 0 ||
    pendingImports.length > 0
  ) {
    return {
      canSubmit: false,
      hideSubmit: false,
      disableSubmit: true,
      status: "pending",
    };
  }
  return {
    canSubmit: true,
    hideSubmit: false,
    disableSubmit: false,
    status: "ready",
  };
}

export interface LinkedMediaSnapshotState {
  imports: LinkedImportRecord[];
  availabilityByAssetId: Record<string, LinkedAssetAvailability>;
}

export function hasActiveLinkedImports(imports: LinkedImportRecord[]): boolean {
  return imports.some((item) => classifyImportStatus(item.status) === "pending");
}

export function hasPendingLinkedMedia(
  imports: LinkedImportRecord[],
  availabilityByAssetId: Record<string, LinkedAssetAvailability>,
): boolean {
  if (hasActiveLinkedImports(imports)) return true;
  return Object.values(availabilityByAssetId).some(
    (item) => classifyAssetAvailability(item.availability) === "pending",
  );
}

export interface LinkedArchivePreflightSummary {
  blocked: boolean;
  unavailableAssets: LinkedAssetAvailability[];
  activeImports: LinkedImportRecord[];
  hasPending: boolean;
}

/** Summarizes server archive preflight results so UI detects offline, changed,
 * unauthorized, verifying, or active-import blockers before consolidation. */
export function summarizeArchivePreflight(
  preflight: Pick<
    LinkedArchivePreflightReport,
    | "offlineAssets"
    | "accessDeniedAssets"
    | "changedAssets"
    | "unboundAssets"
    | "unauthorizedAssets"
    | "verifyingAssets"
    | "activeImports"
  >,
): LinkedArchivePreflightSummary {
  const unavailableAssets: LinkedAssetAvailability[] = [
    ...(preflight.offlineAssets ?? []),
    ...(preflight.accessDeniedAssets ?? []),
    ...(preflight.changedAssets ?? []),
    ...(preflight.unboundAssets ?? []),
    ...(preflight.unauthorizedAssets ?? []),
    ...(preflight.verifyingAssets ?? []),
  ];
  const activeImports = preflight.activeImports ?? [];
  const hasPending =
    (preflight.verifyingAssets?.length ?? 0) > 0 || activeImports.length > 0;
  return {
    blocked: unavailableAssets.length > 0 || activeImports.length > 0,
    unavailableAssets,
    activeImports,
    hasPending,
  };
}

/** Validates desktop native picker responses so grant failures are surfaced as
 * readable errors instead of silently treated as user cancellation. */
export function assertPickerGrants<TGrant>(picked: {
  canceled: boolean;
  grants: TGrant[];
  error?: string;
}): TGrant[] | null {
  if (picked.canceled) return null;
  if (picked.error) throw new Error(picked.error);
  if (picked.grants.length === 0) return null;
  return picked.grants;
}

export function indexAvailabilityByAssetId(
  items: LinkedAssetAvailability[],
): Record<string, LinkedAssetAvailability> {
  const map: Record<string, LinkedAssetAvailability> = {};
  for (const item of items) map[item.assetId] = item;
  return map;
}

export function filterLinkedAssetIds(
  ids: readonly string[],
  projectAssets?: readonly Asset[],
): string[] {
  if (!projectAssets) return [...ids];
  const assetsById = new Map(projectAssets.map((a) => [a.id, a]));
  return ids.filter((id) => {
    const asset = assetsById.get(id);
    // If asset metadata is missing from local snapshot, let Host readiness verify it.
    return !asset || asset.storage?.kind === "linked";
  });
}

export function collectGenerationLinkedDependencies(
  incoming: readonly CanvasNode[],
  projectAssets?: readonly Asset[],
  target?: CanvasNode,
): { assetIds: string[]; importIds: string[] } {
  const assetIds = new Set<string>();
  const importIds = new Set<string>();
  const addSrc = (src?: string, fallbackAssetId?: string) => {
    const imp = parseLinkedImportSource(src);
    if (imp) {
      importIds.add(imp.importId);
      return;
    }
    const parsed = parseAssetSource(src);
    if (parsed) {
      assetIds.add(parsed.assetId);
      return;
    }
    if (fallbackAssetId) assetIds.add(fallbackAssetId);
  };
  for (const node of incoming) {
    addSrc(node.data.src, node.data.backendAssetId);
    for (const res of subjectResources(node.data.subject)) {
      addSrc(res.src, res.assetId);
    }
  }
  // Pinned references intentionally have no incoming canvas edge.
  for (const part of target?.data.promptContent ?? []) {
    if (part.type === "reference" && part.binding === "asset")
      assetIds.add(part.assetId);
  }
  return {
    assetIds: filterLinkedAssetIds([...assetIds], projectAssets),
    importIds: [...importIds],
  };
}

/** A managed-only submission must enter the existing serviceRuns lock
 * synchronously. Only linked dependencies require an asynchronous check. */
export function evaluateGenerationReadiness(params: {
  incoming: readonly CanvasNode[];
  target?: CanvasNode;
  projectAssets?: readonly Asset[];
  checkReadiness: (
    assetIds: string[],
    importIds: string[],
  ) => Promise<LinkedReadinessResponse>;
}): Promise<{ ready: boolean; assetIds: string[]; importIds: string[] }> | null {
  const { assetIds, importIds } = collectGenerationLinkedDependencies(
    params.incoming,
    params.projectAssets,
    params.target,
  );
  if (!assetIds.length && !importIds.length) return null;
  return params.checkReadiness(assetIds, importIds).then(report => ({
    ready: evaluateReadinessGate(report, false).canSubmit, assetIds, importIds,
  }));
}

const EMPTY_LINKED_STATE: LinkedMediaSnapshotState = {
  imports: [],
  availabilityByAssetId: {},
};

interface LinkedMediaStoreEntry {
  projectId: string;
  snapshot: LinkedMediaSnapshotState;
  listeners: Set<() => void>;
  inFlight: Promise<void> | null;
  pendingRefresh: { verifySync: boolean; forceReverify: boolean } | null;
  timer: ReturnType<typeof setTimeout> | null;
}

const linkedMediaStores = new Map<string, LinkedMediaStoreEntry>();

function getLinkedMediaStore(projectId: string): LinkedMediaStoreEntry {
  let entry = linkedMediaStores.get(projectId);
  if (!entry) {
    entry = {
      projectId,
      snapshot: EMPTY_LINKED_STATE,
      listeners: new Set(),
      inFlight: null,
      pendingRefresh: null,
      timer: null,
    };
    linkedMediaStores.set(projectId, entry);
  }
  return entry;
}

function clearStoreTimer(entry: LinkedMediaStoreEntry) {
  if (entry.timer !== null) {
    clearTimeout(entry.timer);
    entry.timer = null;
  }
}

function scheduleStorePoll(entry: LinkedMediaStoreEntry) {
  clearStoreTimer(entry);
  if (entry.listeners.size === 0) return;
  if (
    !hasPendingLinkedMedia(
      entry.snapshot.imports,
      entry.snapshot.availabilityByAssetId,
    )
  ) {
    return;
  }
  entry.timer = setTimeout(() => {
    entry.timer = null;
    if (entry.listeners.size > 0) {
      void refreshLinkedMediaStore(entry.projectId, false, false);
    }
  }, 600);
}

function maybeCleanupStore(entry: LinkedMediaStoreEntry) {
  if (
    entry.listeners.size === 0 &&
    entry.inFlight === null &&
    entry.timer === null &&
    linkedMediaStores.get(entry.projectId) === entry
  ) {
    linkedMediaStores.delete(entry.projectId);
  }
}

function refreshLinkedMediaStore(
  projectId: string,
  verifySync = false,
  forceReverify = false,
): Promise<void> {
  const entry = getLinkedMediaStore(projectId);
  if (entry.inFlight) {
    if (verifySync || forceReverify || entry.pendingRefresh) {
      entry.pendingRefresh = {
        verifySync: Boolean(entry.pendingRefresh?.verifySync || verifySync),
        forceReverify: Boolean(
          entry.pendingRefresh?.forceReverify || forceReverify,
        ),
      };
    }
    return entry.inFlight;
  }
  clearStoreTimer(entry);
  const run = (async () => {
    try {
      const res = await creationClient(projectId).getLinkedMediaStatus(
        verifySync,
        forceReverify,
      );
      entry.snapshot = {
        imports: res.imports,
        availabilityByAssetId: indexAvailabilityByAssetId(res.assets),
      };
      for (const listener of entry.listeners) listener();
    } catch {
      // Transient network/status polling failures keep last known state.
    } finally {
      entry.inFlight = null;
      const queued = entry.pendingRefresh;
      entry.pendingRefresh = null;
      if (queued && entry.listeners.size > 0) {
        void refreshLinkedMediaStore(
          projectId,
          queued.verifySync,
          queued.forceReverify,
        );
      } else {
        scheduleStorePoll(entry);
        maybeCleanupStore(entry);
      }
    }
  })();
  entry.inFlight = run;
  return run;
}

function subscribeLinkedMediaStore(
  projectId: string | undefined,
  enabled: boolean,
  listener: () => void,
): () => void {
  if (!projectId || !enabled) return () => {};
  const entry = getLinkedMediaStore(projectId);
  const firstSubscriber = entry.listeners.size === 0;
  entry.listeners.add(listener);
  if (firstSubscriber) {
    void refreshLinkedMediaStore(projectId, false, false);
  }
  return () => {
    entry.listeners.delete(listener);
    if (entry.listeners.size === 0) {
      clearStoreTimer(entry);
      entry.pendingRefresh = null;
      maybeCleanupStore(entry);
    }
  };
}

function readLinkedMediaSnapshot(
  projectId: string | undefined,
  enabled: boolean,
): LinkedMediaSnapshotState {
  if (!projectId || !enabled) return EMPTY_LINKED_STATE;
  return linkedMediaStores.get(projectId)?.snapshot ?? EMPTY_LINKED_STATE;
}

export function useLinkedMediaState(projectId: string | undefined, enabled = true) {
  const subscribe = useCallback(
    (listener: () => void) =>
      subscribeLinkedMediaStore(projectId, enabled, listener),
    [projectId, enabled],
  );
  const getSnapshot = useCallback(
    () => readLinkedMediaSnapshot(projectId, enabled),
    [projectId, enabled],
  );
  const { imports, availabilityByAssetId } = useSyncExternalStore(
    subscribe,
    getSnapshot,
    () => EMPTY_LINKED_STATE,
  );
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(
    async (verifySync = false, forceReverify = false) => {
      if (!projectId) return;
      if (!enabled && !linkedMediaStores.has(projectId)) return;
      await refreshLinkedMediaStore(projectId, verifySync, forceReverify);
    },
    [enabled, projectId],
  );

  const startLinkedImportFromPicker = useCallback(
    async (multi = true): Promise<LinkedImportRecord[]> => {
      if (!projectId || !window.opendirectorDesktop?.linkedMedia) return [];
      const picked = await window.opendirectorDesktop.linkedMedia.pickFiles({
        projectId,
        multi,
        purpose: "import",
      });
      const grants = assertPickerGrants(picked);
      if (!grants) return [];
      setBusy(true);
      try {
        const items = grants.map((grant) => ({
          grantId: grant.grantId,
          relativePaths: grant.allowedPaths,
        }));
        const started = await creationClient(projectId).startLinkedImports(items);
        await refreshLinkedMediaStore(projectId, false, false);
        return started;
      } finally {
        setBusy(false);
      }
    },
    [projectId],
  );

  const cancelImport = useCallback(
    async (importId: string) => {
      if (!projectId) return;
      await creationClient(projectId).cancelLinkedImport(importId);
      await refreshLinkedMediaStore(projectId, false, false);
    },
    [projectId],
  );

  const retryImport = useCallback(
    async (importId: string, reselect = false) => {
      if (!projectId) return;
      if (reselect && window.opendirectorDesktop?.linkedMedia) {
        const picked = await window.opendirectorDesktop.linkedMedia.pickFiles({
          projectId,
          multi: false,
          purpose: "import",
        });
        const grants = assertPickerGrants(picked);
        if (!grants) return;
        const grant = grants[0];
        const rel = grant.allowedPaths[0];
        if (!rel) return;
        await creationClient(projectId).retryLinkedImport(importId, {
          grantId: grant.grantId,
          relativePath: rel,
          confirmed: true,
        });
      } else {
        await creationClient(projectId).retryLinkedImport(importId);
      }
      await refreshLinkedMediaStore(projectId, false, false);
    },
    [projectId],
  );

  const relinkAssetWithPicker = useCallback(
    async (assetId: string, expectedBindingVersion?: number | null) => {
      if (!projectId || !window.opendirectorDesktop?.linkedMedia) return false;
      const picked = await window.opendirectorDesktop.linkedMedia.pickFiles({
        projectId,
        multi: false,
        purpose: "relink",
      });
      const grants = assertPickerGrants(picked);
      if (!grants) return false;
      const grant = grants[0];
      const rel = grant.allowedPaths[0];
      if (!rel) return false;
      setBusy(true);
      try {
        await creationClient(projectId).relinkLinkedAsset(
          assetId,
          grant.grantId,
          rel,
          expectedBindingVersion ?? undefined,
        );
        await refreshLinkedMediaStore(projectId, false, false);
        return true;
      } finally {
        setBusy(false);
      }
    },
    [projectId],
  );

  const relinkFolderWithPicker = useCallback(
    async (assetIds?: string[]) => {
      if (!projectId || !window.opendirectorDesktop?.linkedMedia) return null;
      const picked = await window.opendirectorDesktop.linkedMedia.pickFolder({
        projectId,
      });
      const grants = assertPickerGrants(picked);
      if (!grants) return null;
      setBusy(true);
      try {
        const res = await creationClient(projectId).relinkLinkedFolder(
          grants[0].grantId,
          assetIds,
        );
        await refreshLinkedMediaStore(projectId, false, false);
        return res.results;
      } finally {
        setBusy(false);
      }
    },
    [projectId],
  );

  const previewReplaceAsset = useCallback(
    async (assetId: string): Promise<LinkedReplacePreview | null> => {
      if (!projectId) return null;
      return creationClient(projectId).previewReplaceLinkedAsset(assetId);
    },
    [projectId],
  );

  const replaceAsset = useCallback(
    async (
      assetId: string,
      options: {
        useCurrentBinding?: boolean;
        expectedPreviewDigest: string;
        adoptScope: LinkedReplaceAdoptScope;
      },
    ) => {
      if (!projectId) return null;
      let grantId: string | undefined;
      let relativePath: string | undefined;
      if (!options.useCurrentBinding) {
        if (!window.opendirectorDesktop?.linkedMedia) return null;
        const picked = await window.opendirectorDesktop.linkedMedia.pickFiles({
          projectId,
          multi: false,
          purpose: "replace",
        });
        const grants = assertPickerGrants(picked);
        if (!grants) return null;
        grantId = grants[0].grantId;
        relativePath = grants[0].allowedPaths[0];
        if (!relativePath) return null;
      }
      setBusy(true);
      try {
        const res = await creationClient(projectId).replaceLinkedAsset(assetId, {
          ...(grantId && relativePath ? { grantId, relativePath } : {}),
          expectedPreviewDigest: options.expectedPreviewDigest,
          adoptScope: options.adoptScope,
        });
        await creationClient(projectId).refresh();
        await refreshLinkedMediaStore(projectId, false, false);
        return res;
      } finally {
        setBusy(false);
      }
    },
    [projectId],
  );

  const consolidateAsset = useCallback(
    async (assetId: string) => {
      if (!projectId) return null;
      setBusy(true);
      try {
        const res = await creationClient(projectId).consolidateLinkedAsset(assetId);
        await creationClient(projectId).refresh();
        await refreshLinkedMediaStore(projectId, false, false);
        return res;
      } finally {
        setBusy(false);
      }
    },
    [projectId],
  );

  return {
    imports,
    availabilityByAssetId,
    busy,
    refresh,
    startLinkedImportFromPicker,
    cancelImport,
    retryImport,
    relinkAssetWithPicker,
    relinkFolderWithPicker,
    previewReplaceAsset,
    replaceAsset,
    consolidateAsset,
  };
}
