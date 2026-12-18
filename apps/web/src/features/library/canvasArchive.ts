import type { Asset as ProjectAsset, AssetRef } from "../../contracts/generated.ts";
import type { CanvasDocument, TimelineTextSourceView } from "../providers/model.ts";
import {
  TIMELINE_TEXT_CAPABILITY,
  timelineHasTextResources,
} from "../timeline/timeline.ts";
import { parseDocument } from "../canvas/storage.ts";
import { readZip } from "./zipArchive.ts";
import { tNow } from "../../i18n/messages.ts";

/** A `.canvas` file is a ZIP archive: `manifest.json` describes the export,
 * `canvas.json` is the document and `assets/` holds the media bytes. Keeps the
 * document readable and stops embedded base64 from bloating a single file. */
export const CANVAS_ARCHIVE_MAGIC = "opendirector-canvas";
/** v3 protects timeline text and its bundled font/source resources.
 * v2 records generation provenance; v1/v2 remain readable for older documents. */
export const CANVAS_ARCHIVE_VERSION = 3;
export const CANVAS_DOCUMENT_ENTRY = "canvas.json";
export const CANVAS_ASSET_DIRECTORY = "assets";

/** Field names that hold media: node sources, palettes and adopted outputs. */
export const MEDIA_FIELDS = new Set(["src", "sourceImageUri", "output"]);

export function textResources(document: CanvasDocument) {
  return [...document.nodes, ...(document.hiddenNodes ?? [])].flatMap(
    (node) => {
      const timeline = node.data.timeline;
      return [
        ...(timeline?.fonts ?? []).map((view) => ({
          view: view as TimelineTextSourceView,
          kind: "file" as const,
          identity: `font:${node.id}:${view.id}`,
        })),
        ...(timeline?.overlays ?? []).flatMap((overlay) =>
          overlay.source
            ? [
                {
                  view: overlay.source,
                  kind: "text" as const,
                  identity: `source:${node.id}:${overlay.id}`,
                },
              ]
            : [],
        ),
      ];
    },
  );
}

/** A shared source identity must describe the same input before and during import. */
export function timelineResourceIdentity(
  view: TimelineTextSourceView,
  kind: "file" | "text",
  fallbackIdentity: string,
  sources: Map<string, string>,
) {
  const original = view.asset;
  const identity = original
    ? `asset:${original.kind}:${original.assetId}:${original.revision}:${original.fingerprint}`
    : view.importIdentity ?? fallbackIdentity;
  const input = JSON.stringify([kind, view.mimeType, view.src]);
  const known = sources.get(identity);
  if (known !== undefined && known !== input)
    throw new Error(tNow("errors.archive.identityConflict"));
  sources.set(identity, input);
  return identity;
}

export function hasText(document: CanvasDocument): boolean {
  return [...document.nodes, ...(document.hiddenNodes ?? [])].some(
    (node) =>
      node.data.timeline && timelineHasTextResources(node.data.timeline),
  );
}

export async function sha256(data: Uint8Array): Promise<string | undefined> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return undefined;
  const digest = await subtle.digest("SHA-256", data as BufferSource);
  return [...new Uint8Array(digest)]
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

/** Provenance the archive carries so imported generation nodes stay valid.
 * `jobId` and `inputFingerprint` are the original execution identity; the
 * importer records them as an imported generation rather than a live job. */
export interface ArchiveProvenance {
  source: "generated" | "edited" | "rendered" | "upload" | "manual" | "imported";
  importedFrom?: "generated" | "edited";
  jobId?: string;
  inputFingerprint?: string;
  editorDocumentId?: string;
  editorRevision?: number;
}

/** Narrows an untrusted node field into archive provenance, if it fits. */
export function asProvenance(value: unknown): ArchiveProvenance | undefined {
  if (!value || typeof value !== "object") return undefined;
  const record = value as Record<string, unknown>;
  const source = record.source;
  if (
    source !== "generated" &&
    source !== "edited" &&
    source !== "rendered" &&
    source !== "upload" &&
    source !== "imported" &&
    source !== "manual"
  )
    return undefined;
  const provenance: ArchiveProvenance = { source };
  if (source === "imported" && (record.importedFrom === "generated" || record.importedFrom === "edited"))
    provenance.importedFrom = record.importedFrom;
  if (typeof record.jobId === "string") provenance.jobId = record.jobId;
  if (typeof record.inputFingerprint === "string")
    provenance.inputFingerprint = record.inputFingerprint;
  if (typeof record.editorDocumentId === "string")
    provenance.editorDocumentId = record.editorDocumentId;
  if (typeof record.editorRevision === "number")
    provenance.editorRevision = record.editorRevision;
  return provenance;
}

export interface CanvasArchiveContents {
  document: CanvasDocument;
  /** Number of media files restored from `assets/`. */
  assets: number;
  /** Provenance per restored media source, for v2 and later archives. The importer uses
   * this to restore generation bindings instead of inventing one. */
  provenance: Map<string, ArchiveProvenance>;
}

export interface ArchiveManifest {
  magic?: unknown;
  formatVersion?: unknown;
  document?: unknown;
  requiredCapabilities?: unknown;
  assets?: {
    path?: unknown;
    kind?: ProjectAsset["kind"];
    mimeType?: unknown;
    provenance?: unknown;
    byteSize?: unknown;
    sha256?: unknown;
  }[];
}

const BASE64_ALPHABET =
  "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
/** Character codes of the alphabet, read as bytes when encoding. */
const BASE64_CODES = new Uint8Array(64);
for (let code = 0; code < 64; code++)
  BASE64_CODES[code] = BASE64_ALPHABET.charCodeAt(code);
/** `=` pads the final group when the byte count is not a multiple of three. */
const BASE64_PAD = 61;

/** Standard base64 with padding, the same text `btoa` returns for the
 * equivalent binary string. Writes four ASCII bytes per three input bytes into
 * a buffer and decodes once: an import re-encodes the whole media payload, and
 * one multi-megabyte intermediate string per asset cost more than reading and
 * decompressing the archive itself. */
function base64(bytes: Uint8Array): string {
  const out = new Uint8Array(Math.ceil(bytes.length / 3) * 4);
  let to = 0;
  let from = 0;
  for (; from + 2 < bytes.length; from += 3) {
    const triple =
      (bytes[from]! << 16) | (bytes[from + 1]! << 8) | bytes[from + 2]!;
    out[to++] = BASE64_CODES[(triple >>> 18) & 63]!;
    out[to++] = BASE64_CODES[(triple >>> 12) & 63]!;
    out[to++] = BASE64_CODES[(triple >>> 6) & 63]!;
    out[to++] = BASE64_CODES[triple & 63]!;
  }
  const rest = bytes.length - from;
  if (rest > 0) {
    const triple =
      (bytes[from]! << 16) | (rest === 2 ? bytes[from + 1]! << 8 : 0);
    out[to++] = BASE64_CODES[(triple >>> 18) & 63]!;
    out[to++] = BASE64_CODES[(triple >>> 12) & 63]!;
    out[to++] = rest === 2 ? BASE64_CODES[(triple >>> 6) & 63]! : BASE64_PAD;
    out[to++] = BASE64_PAD;
  }
  // Every encoded byte is ASCII, so a latin1 decode copies it as one string.
  return new TextDecoder("latin1").decode(out.subarray(0, to));
}

/** Reads a `.canvas` archive back into a document whose media is inline again.
 * The exporter stores relative paths, so importing needs no project history. */
export async function readCanvasArchive(
  file: Blob,
): Promise<CanvasArchiveContents> {
  const files = await readZip(file);
  const manifestEntry = files.get("manifest.json");
  if (!manifestEntry) throw new Error(tNow("errors.archive.noManifest"));
  let manifest: ArchiveManifest;
  try {
    manifest = JSON.parse(new TextDecoder().decode(manifestEntry));
  } catch {
    throw new Error(tNow("errors.archive.manifestInvalid"));
  }
  return restoreCanvasArchive(manifest, (path) => {
    const entry = files.get(path);
    if (!entry) throw new Error(tNow("errors.archive.missingDocument", { path }));
    try {
      return JSON.parse(new TextDecoder().decode(entry));
    } catch {
      throw new Error(tNow("errors.archive.documentInvalid"));
    }
  }, files);
}

/** A local lookup for this import only. Neither the capability nor a host path
 * belongs in the canvas or in a persisted command. */
export interface ArchiveMedia {
  preparationId: string;
  entries: Map<string, { path: string; kind: ProjectAsset["kind"]; ref?: AssetRef }>;
}

export async function restoreCanvasArchive(
  manifest: ArchiveManifest,
  readDocument: (path: string) => unknown,
  files: Map<string, Uint8Array> | ArchiveMedia,
): Promise<CanvasArchiveContents> {
  if (
    !manifest ||
    typeof manifest !== "object" ||
    manifest.magic !== CANVAS_ARCHIVE_MAGIC
  )
    throw new Error(tNow("errors.archive.notCanvas"));
  const version = manifest.formatVersion;
  if (
    typeof version !== "number" ||
    !Number.isSafeInteger(version) ||
    version < 1
  )
    throw new Error(tNow("errors.archive.versionInvalid"));
  if (version > CANVAS_ARCHIVE_VERSION)
    throw new Error(tNow("errors.archive.versionNewer", { version }));
  const capabilities =
    manifest.requiredCapabilities === undefined
      ? []
      : manifest.requiredCapabilities;
  if (
    !Array.isArray(capabilities) ||
    capabilities.some(
      (capability) => capability !== TIMELINE_TEXT_CAPABILITY,
    ) ||
    (version === 3 && !capabilities.includes(TIMELINE_TEXT_CAPABILITY))
  )
    throw new Error(tNow("errors.timeline.capabilityUnsupported"));
  const documentPath =
    typeof manifest.document === "string" && manifest.document
      ? manifest.document
      : CANVAS_DOCUMENT_ENTRY;
  const parsed = parseDocument(readDocument(documentPath));
  if (!parsed.ok) throw new Error(parsed.error.message);
  const document = parsed.value;
  if (hasText(document) && version < 3)
    throw new Error(tNow("errors.archive.versionInvalid"));
  const mimeTypes = new Map<string, string>();
  const sources = new Map<string, string>();
  const provenances = new Map<string, ArchiveProvenance>();
  if (manifest.assets !== undefined && !Array.isArray(manifest.assets))
    throw new Error(tNow("errors.archive.manifestInvalid"));
  for (const asset of manifest.assets ?? []) {
    if (typeof asset?.path !== "string" || !asset.path.startsWith("assets/") ||
        typeof asset.mimeType !== "string" || mimeTypes.has(asset.path))
      throw new Error(tNow("errors.archive.manifestInvalid"));
    if (files instanceof Map) {
      const bytes = files.get(asset.path);
      if (!bytes)
        throw new Error(tNow("errors.archive.missingMedia", { entry: asset.path }));
      if (
        (asset.byteSize !== undefined && asset.byteSize !== bytes.length) ||
        (asset.sha256 !== undefined &&
          (typeof asset.sha256 !== "string" ||
            !/^[a-f0-9]{64}$/.test(asset.sha256) ||
            (await sha256(bytes)) !== asset.sha256))
      )
        throw new Error(tNow("errors.archive.integrity"));
    } else {
      if (!asset.kind) throw new Error(tNow("errors.archive.manifestInvalid"));
      const src = "urn:uuid:" + crypto.randomUUID();
      files.entries.set(src, { path: asset.path, kind: asset.kind });
      sources.set(asset.path, src);
    }
    mimeTypes.set(asset.path, asset.mimeType);
    const provenance = version >= 2 && asProvenance(asset.provenance);
    if (provenance) provenances.set(asset.path, provenance);
  }
  const restoredUrls = new Map<string, string>();
  const provenance = new Map<string, ArchiveProvenance>();
  const restore = (entry: string) => {
    const previous = restoredUrls.get(entry);
    if (previous) return previous;
    if (!mimeTypes.has(entry))
      throw new Error(tNow("errors.archive.missingMedia", { entry }));
    const url = files instanceof Map
      ? "data:" + (mimeTypes.get(entry) || "application/octet-stream") + ";base64," + base64(files.get(entry)!)
      : sources.get(entry)!;
    restoredUrls.set(entry, url);
    const known = provenances.get(entry);
    if (known) provenance.set(url, known);
    return url;
  };
  const visit = (value: unknown, textEvidence = false): void => {
    if (!value || typeof value !== "object") return;
    const record = value as Record<string, unknown>;
    for (const [key, entry] of Object.entries(record)) {
      if (typeof entry === "object") {
        visit(entry, key === "generationEvidence" && record.kind === "text");
        continue;
      }
      if (textEvidence && key === "output") continue;
      if (!MEDIA_FIELDS.has(key) || typeof entry !== "string") continue;
      if (!entry || /^data:/i.test(entry)) continue;
      if (/^blob:/i.test(entry))
        throw new Error(tNow("errors.archive.transientReference"));
      const src = restore(entry);
      const staged = files instanceof Map ? undefined : files.entries.get(src);
      if (staged && key === "src" && typeof record.kind === "string" &&
          ["image", "audio", "video", "file"].includes(record.kind) && record.kind !== staged.kind)
        throw new Error(tNow("errors.archive.integrity"));
      record[key] = src;
    }
  };
  const bundledViews = textResources(document).filter(({ view }) => {
    if (!view.src)
      throw new Error(tNow("errors.archive.textResourceMissing", { title: view.title }));
    return view.src.startsWith(`${CANVAS_ASSET_DIRECTORY}/`) && mimeTypes.has(view.src);
  });
  visit(document);
  for (const node of [...document.nodes, ...(document.hiddenNodes ?? [])]) {
    const web = node.data.motion?.web;
    if (!web) continue;
    // HTML prose and labels may also contain quoted "assets/..." examples.
    // Resolve actual URL positions, preserving quotes, fragments and queries.
    const css = (text: string) => text.replace(
      /(\burl\(\s*["']?)(assets\/[^)"'?#]+?)(?=[?#]|["']?\s*\))/gi,
      (_, prefix: string, path: string) => prefix + restore(path),
    );
    web.html = web.html.replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, css);
    web.html = web.html.replace(/<[a-z](?:[^>"']|"[^"]*"|'[^']*')*>/gi, tag =>
      tag.replace(/(\s+)([\w:-]+)(\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)/g,
        (match, space: string, name: string, equals: string, value: string) => {
          if (name.toLowerCase() === "style") return space + name + equals + css(value);
          if (name.toLowerCase() === "srcset")
            return space + name + equals + value.replace(/(^|["'\s,])(assets\/[^"'\s,?#]+)/g,
              (_, prefix: string, path: string) => prefix + restore(path));
          if (!/^(src|poster|href|xlink:href)$/i.test(name)) return match;
          return space + name + equals + value.replace(/^(["']?)(assets\/[^"'?#]+)/,
            (_, quote: string, path: string) => quote + restore(path));
        }),
    );
    web.css = css(web.css);
    if (web.script) web.script = web.script.replace(
      /(["'\x60])(assets\/[^"'\x60?#]+)(?=\1|[?#])/g,
      (match, quote: string, path: string) => mimeTypes.has(path) ? quote + restore(path) : match,
    );
  }
  const timelineSources = new Map<string, string>();
  for (const { view, identity, kind } of bundledViews) {
    if (!(files instanceof Map)) {
      const entry = files.entries.get(view.src!);
      if (entry?.kind !== kind || (kind === "file" && !mimeTypes.get(entry.path)?.startsWith("font/")))
        throw new Error(tNow("errors.archive.integrity"));
    }
    view.importIdentity = timelineResourceIdentity(view, kind, identity, timelineSources);
    delete view.asset;
  }
  return { document, assets: restoredUrls.size, provenance };
}
