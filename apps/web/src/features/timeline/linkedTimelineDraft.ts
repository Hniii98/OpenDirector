import type { Asset } from "../../contracts/generated.ts";
import type { LinkedReadinessResponse } from "../../backend/creationClient.ts";
import {
  assetSource,
  parseAssetSource,
  parseLinkedImportSource,
} from "../../backend/assetSource.ts";
import {
  evaluateReadinessGate,
  filterLinkedAssetIds,
} from "../library/linkedMediaState.ts";
import type { CanvasResource, TimelineData } from "../providers/model.ts";

export function resolveTimelineProjectId(
  explicitProjectId: string | undefined,
  timeline: TimelineData,
  canvasResources: readonly CanvasResource[] = [],
  projectResources: readonly CanvasResource[] = [],
): string | undefined {
  if (explicitProjectId) return explicitProjectId;
  for (const track of timeline.tracks) {
    for (const clip of track.clips) {
      const parsed =
        parseAssetSource(clip.resource.src) ??
        parseLinkedImportSource(clip.resource.src);
      if (parsed) return parsed.projectId;
    }
  }
  for (const res of [
    ...(timeline.importedAssets ?? []),
    ...canvasResources,
    ...projectResources,
  ]) {
    const parsed = parseAssetSource(res.src) ?? parseLinkedImportSource(res.src);
    if (parsed) return parsed.projectId;
  }
  return undefined;
}

function isStagedResource(res: CanvasResource): string | undefined {
  if (res.stagedImportId) return res.stagedImportId;
  return parseLinkedImportSource(res.src)?.importId;
}

function resolvedAssetId(res: CanvasResource): string | undefined {
  if (isStagedResource(res)) return undefined;
  if (res.assetId) return res.assetId;
  return parseAssetSource(res.src)?.assetId;
}

/** Collects only dependencies actually used by clips on timeline tracks. */
export function collectTimelineDependencies(timeline: TimelineData): {
  assetIds: string[];
  importIds: string[];
} {
  const assetIds = new Set<string>();
  const importIds = new Set<string>();
  for (const track of timeline.tracks) {
    for (const clip of track.clips) {
      const imp = isStagedResource(clip.resource);
      if (imp) {
        importIds.add(imp);
        continue;
      }
      const aid = resolvedAssetId(clip.resource);
      if (aid) assetIds.add(aid);
    }
  }
  return {
    assetIds: [...assetIds],
    importIds: [...importIds],
  };
}

/** Builds a formal TimelineData snapshot for apply/export per architecture.md §4.1.1:
 * - Keeps all tracks & clips unchanged.
 * - Keeps all registered importedAssets (even if no clip uses them).
 * - Excludes unregistered staged imports from formal.importedAssets when not on any track,
 *   recording their importIds in sessionOnlyImportIds. */
export function buildFormalTimelineSnapshot(timeline: TimelineData): {
  formal: TimelineData;
  sessionOnlyImportIds: string[];
  clipAssetIds: string[];
  clipImportIds: string[];
} {
  const deps = collectTimelineDependencies(timeline);
  const clipImportSet = new Set(deps.importIds);
  const sessionOnlyImportIds: string[] = [];
  let filteredImported = timeline.importedAssets;
  if (timeline.importedAssets) {
    const nextImported: CanvasResource[] = [];
    let changed = false;
    for (const res of timeline.importedAssets) {
      const imp = isStagedResource(res);
      if (imp && !clipImportSet.has(imp)) {
        sessionOnlyImportIds.push(imp);
        changed = true;
        continue;
      }
      nextImported.push(res);
    }
    if (changed) filteredImported = nextImported;
  }
  const formal: TimelineData =
    filteredImported === timeline.importedAssets
      ? timeline
      : { ...timeline, importedAssets: filteredImported };
  return {
    formal,
    sessionOnlyImportIds,
    clipAssetIds: deps.assetIds,
    clipImportIds: deps.importIds,
  };
}

function resolveResourceInPlace(
  res: CanvasResource,
  importId: string,
  assetId: string,
  projectId: string,
): CanvasResource {
  const imp = isStagedResource(res);
  const parsed = parseLinkedImportSource(res.src);
  if (imp !== importId && !(parsed?.projectId === projectId && parsed?.importId === importId)) {
    return res;
  }
  const { stagedImportId: _dropped, ...rest } = res;
  return {
    ...rest,
    ...(res.id === "staged:" + importId ? { id: assetId } : {}),
    assetId,
    src: assetSource(projectId, assetId),
  };
}

export function resolveStagedImportInTimeline(
  timeline: TimelineData,
  importId: string,
  assetId: string,
  projectId: string,
): TimelineData {
  let tracksChanged = false;
  const nextTracks = timeline.tracks.map((track) => {
    let clipsChanged = false;
    const nextClips = track.clips.map((clip) => {
      const updatedRes = resolveResourceInPlace(
        clip.resource,
        importId,
        assetId,
        projectId,
      );
      if (updatedRes === clip.resource) return clip;
      clipsChanged = true;
      return { ...clip, resource: updatedRes };
    });
    if (!clipsChanged) return track;
    tracksChanged = true;
    return { ...track, clips: nextClips };
  });

  let importedChanged = false;
  const nextImported = timeline.importedAssets?.map((res) => {
    const updated = resolveResourceInPlace(res, importId, assetId, projectId);
    if (updated !== res) importedChanged = true;
    return updated;
  });

  if (!tracksChanged && !importedChanged) return timeline;
  return {
    ...timeline,
    tracks: tracksChanged ? nextTracks : timeline.tracks,
    ...(timeline.importedAssets !== undefined
      ? { importedAssets: importedChanged ? nextImported : timeline.importedAssets }
      : {}),
  };
}

export function resolveStagedImportInTimelineHistory(
  stack: TimelineData[],
  importId: string,
  assetId: string,
  projectId: string,
): TimelineData[] {
  let anyChanged = false;
  const next = stack.map((entry) => {
    const updated = resolveStagedImportInTimeline(
      entry,
      importId,
      assetId,
      projectId,
    );
    if (updated !== entry) anyChanged = true;
    return updated;
  });
  return anyChanged ? next : stack;
}

export function hasUnresolvedStagedReferences(timeline: TimelineData): boolean {
  const temporary = (src?: string) =>
    !!src && /^(?:opendirector-import:)|\/linked-media\/imports\/|[?&]stream_token=/i.test(src);
  for (const track of timeline.tracks) {
    for (const clip of track.clips) {
      if (clip.resource.stagedImportId !== undefined || temporary(clip.resource.src)) return true;
    }
  }
  for (const res of timeline.importedAssets ?? []) {
    if (res.stagedImportId !== undefined || temporary(res.src)) return true;
  }
  for (const font of timeline.fonts ?? []) {
    if (temporary(font.src)) return true;
  }
  for (const overlay of timeline.overlays ?? []) {
    if (temporary(overlay.source?.src)) {
      return true;
    }
  }
  return false;
}

export async function prepareTimelineSubmission(params: {
  timeline: TimelineData;
  projectId: string | undefined;
  projectAssets?: readonly Asset[];
  isStale?: () => boolean;
  checkReadiness: (
    assetIds: string[],
    importIds: string[],
  ) => Promise<LinkedReadinessResponse>;
}): Promise<{
  status: "ready" | "blocked" | "cancelled";
  formalSnapshot: TimelineData;
  sessionOnlyImportIds: string[];
  assetIds: string[];
  importIds: string[];
  resolvedImports: Array<{ importId: string; assetId: string }>;
}> {
  const built = buildFormalTimelineSnapshot(params.timeline);
  const { sessionOnlyImportIds, clipAssetIds, clipImportIds } = built;
  let formal = built.formal;
  const resolvedImports: Array<{ importId: string; assetId: string }> = [];

  if (!params.projectId) {
    if (clipImportIds.length > 0 || hasUnresolvedStagedReferences(formal)) {
      return {
        status: "blocked",
        formalSnapshot: formal,
        sessionOnlyImportIds,
        assetIds: [],
        importIds: clipImportIds,
        resolvedImports,
      };
    }
    return {
      status: "ready",
      formalSnapshot: formal,
      sessionOnlyImportIds,
      assetIds: [],
      importIds: [],
      resolvedImports,
    };
  }

  const linkedClipAssetIds = filterLinkedAssetIds(clipAssetIds, params.projectAssets);
  if (linkedClipAssetIds.length === 0 && clipImportIds.length === 0) {
    if (hasUnresolvedStagedReferences(formal)) {
      return {
        status: "blocked",
        formalSnapshot: formal,
        sessionOnlyImportIds,
        assetIds: [],
        importIds: [],
        resolvedImports,
      };
    }
    return {
      status: "ready",
      formalSnapshot: formal,
      sessionOnlyImportIds,
      assetIds: [],
      importIds: [],
      resolvedImports,
    };
  }

  const report = await params.checkReadiness(linkedClipAssetIds, clipImportIds);
  if (params.isStale?.()) {
    return {
      status: "cancelled",
      formalSnapshot: formal,
      sessionOnlyImportIds,
      assetIds: linkedClipAssetIds,
      importIds: clipImportIds,
      resolvedImports,
    };
  }

  const resolvedMap = new Map<string, string>();
  for (const imp of report.imports) {
    if (
      imp.projectId === params.projectId &&
      imp.status === "registered" &&
      typeof imp.assetId === "string" &&
      imp.assetId.length > 0
    ) {
      resolvedMap.set(imp.importId, imp.assetId);
      resolvedImports.push({ importId: imp.importId, assetId: imp.assetId });
      formal = resolveStagedImportInTimeline(
        formal,
        imp.importId,
        imp.assetId,
        params.projectId,
      );
    }
  }

  const remainingDeps = collectTimelineDependencies(formal);
  const remainingLinkedAssetIds = filterLinkedAssetIds(
    remainingDeps.assetIds,
    params.projectAssets,
  );
  const gate1 = evaluateReadinessGate(report, false);
  if (!gate1.canSubmit) {
    return {
      status: "blocked",
      formalSnapshot: formal,
      sessionOnlyImportIds,
      assetIds: remainingLinkedAssetIds,
      importIds: remainingDeps.importIds,
      resolvedImports,
    };
  }

  if (clipImportIds.length > 0) {
    const allResolved = clipImportIds.every((id) => resolvedMap.has(id));
    if (!allResolved || remainingDeps.importIds.length > 0) {
      return {
        status: "blocked",
        formalSnapshot: formal,
        sessionOnlyImportIds,
        assetIds: remainingLinkedAssetIds,
        importIds:
          remainingDeps.importIds.length > 0
            ? remainingDeps.importIds
            : clipImportIds.filter((id) => !resolvedMap.has(id)),
        resolvedImports,
      };
    }

    const report2 = await params.checkReadiness(remainingLinkedAssetIds, []);
    if (params.isStale?.()) {
      return {
        status: "cancelled",
        formalSnapshot: formal,
        sessionOnlyImportIds,
        assetIds: remainingLinkedAssetIds,
        importIds: [],
        resolvedImports,
      };
    }
    const gate2 = evaluateReadinessGate(report2, false);
    if (!gate2.canSubmit) {
      return {
        status: "blocked",
        formalSnapshot: formal,
        sessionOnlyImportIds,
        assetIds: remainingLinkedAssetIds,
        importIds: [],
        resolvedImports,
      };
    }
  }

  if (hasUnresolvedStagedReferences(formal)) {
    return {
      status: "blocked",
      formalSnapshot: formal,
      sessionOnlyImportIds,
      assetIds: remainingLinkedAssetIds,
      importIds: remainingDeps.importIds,
      resolvedImports,
    };
  }

  return {
    status: "ready",
    formalSnapshot: formal,
    sessionOnlyImportIds,
    assetIds: remainingLinkedAssetIds,
    importIds: [],
    resolvedImports,
  };
}
