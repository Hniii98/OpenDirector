import { motionProjectAssetIds } from "../../motion/motionWebApiAssets.ts";
import { parseAssetSource } from "../../../backend/assetSource.ts";
import { nodeResources } from "../dataBoundary.ts";
import { request } from "../../../backend/api.ts";
import {
  readCanvasArchive, restoreCanvasArchive,
  type ArchiveManifest, type ArchiveMedia,
} from "../../library/canvasArchive.ts";
import { needsStreamingZip } from "../../library/zipArchive.ts";
import type { CanvasDocument } from "../../providers/model.ts";

/** Only the media referenced by this saved canvas needs consolidation. */
export function canvasArchiveAssetIds(document: CanvasDocument) {
  const ids = new Set<string>();
  const addSource = (src: string | undefined) => {
    const ref = parseAssetSource(src);
    if (ref?.projectId === document.id) ids.add(ref.assetId);
  };
  for (const { data } of [...document.nodes, ...(document.hiddenNodes ?? [])]) {
    addSource(data.src);
    addSource(data.tool?.palette?.sourceImageUri);
    if (data.kind !== "text") addSource(data.generationEvidence?.output);
    addSource(data.imageCrop?.src);
    addSource(data.taskDraft?.selection?.maskDataUrl);
    for (const layer of data.layers?.layers ?? []) {
      if (layer.content.kind === "image") addSource(layer.content.src);
    }
    for (const resource of nodeResources(data)) addSource(resource.src);
    for (const id of motionProjectAssetIds(data.motion?.web, document.id)) ids.add(id);
  }
  return ids;
}

export async function performCanvasArchiveExport(params: {
  prepareExport: () => Promise<{ exportId: string; filename: string }>;
  exportUrl: (exportId: string) => string;
  triggerDownload: (url: string, filename: string) => void;
}): Promise<void> {
  const prepared = await params.prepareExport();
  params.triggerDownload(params.exportUrl(prepared.exportId), prepared.filename);
}

const importPath = "/creation/canvas-archive/import";

export async function performCanvasArchiveImport(params: {
  archive: Blob;
  switchDocument: (
    load: () => Promise<CanvasDocument>,
    fit: boolean,
    throwOnFailure: boolean,
  ) => Promise<boolean>;
  importWorkspaceDocument: (doc: CanvasDocument, media?: ArchiveMedia) => Promise<CanvasDocument>;
}) {
  // A rejected preparation must never fall back to another reader.
  const prepared = await needsStreamingZip(params.archive)
    ? await request<{ preparationId: string; manifest: ArchiveManifest; document: unknown }>(
        importPath, { method: "PUT", body: params.archive },
      )
    : undefined;
  try {
    const media: ArchiveMedia | undefined = prepared && { preparationId: prepared.preparationId, entries: new Map() };
    const contents = prepared && media
      ? await restoreCanvasArchive(prepared.manifest, () => prepared.document, media)
      : await readCanvasArchive(params.archive);
    const switched = await params.switchDocument(
      () => media
        ? params.importWorkspaceDocument(contents.document, media)
        : params.importWorkspaceDocument(contents.document),
      true,
      true,
    );
    return { title: contents.document.title, assets: contents.assets, switched };
  } finally {
    if (prepared) {
      await request(importPath + "/" + encodeURIComponent(prepared.preparationId), {
        method: "DELETE",
      }).catch((error) => console.warn("Archive cleanup failed", error));
    }
  }
}
