import { dataUrlToBlob, downloadFilename } from "../../../apps/web/src/features/library/downloadAssets.ts";
import {
  CANVAS_ARCHIVE_MAGIC, CANVAS_ARCHIVE_VERSION, CANVAS_DOCUMENT_ENTRY, CANVAS_ASSET_DIRECTORY,
  MEDIA_FIELDS, textResources, hasText, sha256, asProvenance, type ArchiveProvenance,
} from "../../../apps/web/src/features/library/canvasArchive.ts";
import { createZip, type ZipEntry } from "../../../apps/web/src/features/library/zipArchive.ts";
import { parseAssetSource } from "../../../apps/web/src/backend/assetSource.ts";
import { tNow } from "../../../apps/web/src/i18n/messages.ts";
import { TIMELINE_TEXT_CAPABILITY } from "../../../apps/web/src/features/timeline/timeline.ts";
import type { CanvasDocument } from "../../../apps/web/src/features/providers/model.ts";

const UNSAFE_FILE_NAME = /[\\/:*?"<>|\u0000-\u001f\u007f]/g;

interface CanvasArchiveOptions {
  read?: (src: string, mimeType?: string) => Promise<Blob>;
  now?: Date;
}

async function readMedia(src: string): Promise<Blob> {
  if (/^data:/i.test(src)) return dataUrlToBlob(src);
  const response = await fetch(src);
  if (!response.ok) throw new Error(tNow("errors.archive.readMedia"));
  return response.blob();
}

function fileName(value: string, fallback: string): string {
  const cleaned = value
    .replace(UNSAFE_FILE_NAME, "_")
    .replace(/\s+/g, "_")
    .replace(/_+/g, "_")
    .replace(/^[._]+|[._]+$/g, "");
  return cleaned.slice(0, 80) || fallback;
}

function uniquePath(
  title: string,
  mimeType: string,
  taken: Set<string>,
): string {
  const name = fileName(
    downloadFilename(title, mimeType),
    tNow("errors.archive.mediaFallback"),
  );
  if (!taken.has(name)) {
    taken.add(name);
    return name;
  }
  const dot = name.lastIndexOf(".");
  const stem = dot > 0 ? name.slice(0, dot) : name;
  const extension = dot > 0 ? name.slice(dot) : "";
  for (let index = 2; ; index++) {
    const candidate = `${stem}-${index}${extension}`;
    if (!taken.has(candidate)) {
      taken.add(candidate);
      return candidate;
    }
  }
}

interface Asset {
  path: string;
  data: Uint8Array;
  mimeType: string;
  byteSize: number;
  sha256?: string;
  provenance?: ArchiveProvenance;
}

export async function buildCanvasArchiveFixture(
  document: CanvasDocument,
  options: CanvasArchiveOptions = {},
) {
  const read = options.read ?? readMedia;
  const copy = structuredClone(document);
  const paths = new Map<string, string>();
  const byDigest = new Map<string, string>();
  const taken = new Set<string>();
  const assets: Asset[] = [];

  const register = async (
    src: string,
    title: string,
    mimeType: string,
    provenance?: ArchiveProvenance,
  ): Promise<string> => {
    const known = paths.get(src);
    if (known) return known;
    const blob = await read(src, mimeType);
    const bytes = new Uint8Array(await blob.arrayBuffer());
    const type = blob.type || mimeType;
    const digest = await sha256(bytes);
    const shared = digest ? byDigest.get(digest) : undefined;
    if (shared) {
      paths.set(src, shared);
      return shared;
    }
    const path = `${CANVAS_ASSET_DIRECTORY}/${uniquePath(title, type, taken)}`;
    assets.push({
      path,
      data: bytes,
      mimeType: type,
      byteSize: bytes.length,
      sha256: digest,
      provenance,
    });
    if (digest) byDigest.set(digest, path);
    paths.set(src, path);
    return path;
  };

  const visit = async (
    value: unknown,
    title: string,
    mimeType: string,
    provenance?: ArchiveProvenance,
    textEvidence = false,
  ): Promise<void> => {
    if (!value || typeof value !== "object") return;
    const record = value as Record<string, unknown>;
    if ("stagedImportId" in record || "stream_token" in record || "streamToken" in record || "streamUrl" in record)
      throw new Error(tNow("errors.archive.transientReference"));
    const ownTitle = typeof record.title === "string" ? record.title : title;
    const ownType =
      typeof record.mimeType === "string" ? record.mimeType : mimeType;
    // A node states where its own picture came from; descendants inherit it.
    const ownProvenance =
      asProvenance(record.generationProvenance) ?? provenance;
    for (const [key, entry] of Object.entries(record)) {
      if (textEvidence && key === "output") continue;
      if (MEDIA_FIELDS.has(key) && typeof entry === "string" &&
          /opendirector-import:\/\/|stream_token=|\/linked-media\//i.test(entry))
        throw new Error(tNow("errors.archive.transientReference"));
      if (
        MEDIA_FIELDS.has(key) &&
        typeof entry === "string" &&
        (/^(data|blob):/i.test(entry) ||
          parseAssetSource(entry) ||
          /^\/api\/creation\/projects\/[0-9a-f-]{8,64}\/assets\/[0-9a-f-]{8,64}\/(?:content|browser-image)$/i.test(
            entry,
          ))
      )
        record[key] = await register(entry, ownTitle, ownType, ownProvenance);
      else if (typeof entry === "object")
        await visit(entry, ownTitle, ownType, ownProvenance, key === "generationEvidence" && record.kind === "text");
    }
  };

  // Timeline Views may expose project media URLs as well as data/blob URLs.
  // Every font and original text source is required for a portable archive.
  for (const { view } of textResources(copy)) {
    if (!view.src)
      throw new Error(
        tNow("errors.archive.textResourceMissing", { title: view.title }),
      );
    view.src = await register(view.src, view.title, view.mimeType);
  }
  await visit(copy, document.title, "");
  if (paths.size > 0 || [...copy.nodes, ...(copy.hiddenNodes ?? [])].some(node => node.data.motion?.web)) {
    const exportMap = new Map<string, string>();
    for (const [origSrc, archivePath] of paths) {
      exportMap.set(origSrc, archivePath);
      const parsedAsset = parseAssetSource(origSrc);
      if (parsedAsset) {
        exportMap.set(
          `/api/creation/projects/${parsedAsset.projectId}/assets/${parsedAsset.assetId}/content`,
          archivePath,
        );
        exportMap.set(
          `/api/creation/projects/${parsedAsset.projectId}/assets/${parsedAsset.assetId}/browser-image`,
          archivePath,
        );
      }
      try {
        const parsed = new URL(origSrc, "http://127.0.0.1");
        if (parsed.pathname.startsWith("/api/creation/projects/")) {
          exportMap.set(parsed.pathname, archivePath);
        }
      } catch {}
    }
    const rewriteWeb = (s: string, script = false) => {
      let cur = s;
      for (const [oldU, newU] of exportMap) {
        if (cur.includes(oldU)) cur = cur.split(oldU).join(newU);
      }
      const positions = script
        ? /["'\x60]([^"'\x60\s]+)["'\x60]/g
        : /(?:\b(?:src|poster|href)\s*=\s*|\burl\(\s*)["']?([^"'\s)>]+)/gi;
      const candidates = /\bsrcset\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)/gi;
      for (const [, url] of [...cur.matchAll(positions), ...cur.matchAll(candidates)]) {
        if (/opendirector-(?:asset|import):\/\/|\/api\/creation\/projects\/|stream_token=|\/linked-media\/|blob:|file:\/\//i.test(url))
          throw new Error(tNow("errors.archive.transientReference"));
      }
      return cur;
    };
    for (const node of [...copy.nodes, ...(copy.hiddenNodes ?? [])]) {
      const web = node.data.motion?.web;
      if (web) {
        web.html = rewriteWeb(web.html);
        web.css = rewriteWeb(web.css);
        if (web.script) web.script = rewriteWeb(web.script, true);
      }
    }
  }

  const canvasJson = `${JSON.stringify(copy, null, 2)}\n`;
  if (/:\s*"blob:/i.test(canvasJson))
    throw new Error(tNow("errors.archive.transientMedia"));

  const manifest = {
    magic: CANVAS_ARCHIVE_MAGIC,
    formatVersion: hasText(copy) ? CANVAS_ARCHIVE_VERSION : 2,
    ...(hasText(copy)
      ? { requiredCapabilities: [TIMELINE_TEXT_CAPABILITY] }
      : {}),
    name: document.title,
    exportedAt: (options.now ?? new Date()).toISOString(),
    document: CANVAS_DOCUMENT_ENTRY,
    assets: assets.map(({ data: _, ...entry }) => entry),
  };
  const entries: ZipEntry[] = [
    {
      path: "manifest.json",
      data: new TextEncoder().encode(`${JSON.stringify(manifest, null, 2)}\n`),
      compress: true,
    },
    {
      path: CANVAS_DOCUMENT_ENTRY,
      data: new TextEncoder().encode(canvasJson),
      compress: true,
    },
    ...assets.map((asset) => ({ path: asset.path, data: asset.data })),
  ];
  return {
    blob: await createZip(entries, options.now ?? new Date()),
    filename: `${fileName(document.title, tNow("errors.archive.canvasFallback"))}.canvas`,
    assets: assets.map((asset) => asset.path),
  };
}
