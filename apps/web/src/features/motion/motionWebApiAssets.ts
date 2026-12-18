import { useEffect, useMemo, useState } from "react";
import { headers } from "../../backend/api.ts";
import { parseAssetSource } from "../../backend/assetSource.ts";
import { resolveMediaSource } from "../../backend/creationClient.ts";
import type { MotionWebDoc, MotionWebMediaBinding } from "./motionWebDoc.ts";

export const PENDING_ASSET_DATA_URI =
  "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7";

export const MAX_INLINE_IMAGE_DATA_URI_BYTES = 4 * 1024 * 1024;

export interface SandboxSafeAssetEntry {
  url: string;
  blob?: Blob;
}

type MotionSource = Pick<MotionWebDoc, "html" | "css" | "script">;

function projectAssetPattern(id: string) {
  return `opendirector-asset://(${id})/(${id})|/api/creation/projects/(${id})/assets/(${id})/(?:content|browser-image)`;
}

const PROJECT_ASSET_RE = new RegExp(projectAssetPattern(/[^/"'\s?#()]+/.source), "gi");
const LOCAL_MOTION_API_ASSET_RE = new RegExp(
  "(?:" + [
    projectAssetPattern("[0-9a-f-]{8,64}"),
    /blob:https?:\/\/[0-9a-zA-Z.:[\]_-]+\/[0-9a-zA-Z_-]{1,128}/.source,
    /\/api\/library\/items\/[0-9a-f-]{8,64}\/content/.source,
  ].join("|") + ")" + /(?=$|["'\x60)>,\s\\?&#])/.source,
  "gi",
);

const MAX_CACHED_ASSETS = 160;
const EMPTY_IFRAME_BLOBS: Readonly<Record<string, Blob>> = Object.freeze({});
const resolvedAssetCache = new Map<string, SandboxSafeAssetEntry>();
const inflightFetches = new Map<string, Promise<SandboxSafeAssetEntry | null>>();
let nextSandboxBlobSeq = 1;

function mayContainSandboxBlockedAssetUrl(text: string | undefined): boolean {
  if (!text) return false;
  return (
    text.includes("/api/") ||
    text.includes("opendirector-asset://") ||
    text.includes("blob:http://") ||
    text.includes("blob:https://")
  );
}

function motionFields(web: MotionSource | null | undefined) {
  return web ? [web.html, web.css, web.script] : [];
}

export function* motionProjectAssetIds(web: MotionSource | undefined, projectId: string) {
  for (const field of motionFields(web)) {
    if (!field) continue;
    for (const match of field.matchAll(PROJECT_ASSET_RE)) {
      if ((match[1] ?? match[3]).toLowerCase() === projectId.toLowerCase())
        yield match[2] ?? match[4];
    }
  }
}

export function extractMotionApiAssetUrls(
  web: MotionSource | null | undefined,
  mediaBindings?: readonly MotionWebMediaBinding[],
): string[] {
  const seen = new Set<string>();
  const scan = (text: string | undefined) => {
    if (!text || !mayContainSandboxBlockedAssetUrl(text)) return;
    for (const [url] of text.matchAll(LOCAL_MOTION_API_ASSET_RE)) seen.add(url);
  };
  for (const field of motionFields(web)) scan(field);
  for (const item of mediaBindings ?? []) scan(item.src);
  return Array.from(seen);
}

function replaceApiUrlsInText(
  text: string,
  resolvedMap: Readonly<Record<string, string>>,
  fallbackUrl?: string,
): string {
  if (!mayContainSandboxBlockedAssetUrl(text)) return text;
  LOCAL_MOTION_API_ASSET_RE.lastIndex = 0;
  return text.replace(LOCAL_MOTION_API_ASSET_RE, (url) => {
    if (url in resolvedMap) return resolvedMap[url];
    return fallbackUrl !== undefined ? fallbackUrl : url;
  });
}

export function rewriteMotionWebApiUrls(
  web: MotionWebDoc,
  resolvedMap: Readonly<Record<string, string>>,
  pendingPlaceholder: string = PENDING_ASSET_DATA_URI,
): MotionWebDoc {
  const nextHtml = replaceApiUrlsInText(web.html, resolvedMap, pendingPlaceholder);
  const nextCss = replaceApiUrlsInText(web.css, resolvedMap, pendingPlaceholder);
  const nextScript = replaceApiUrlsInText(web.script ?? "", resolvedMap, pendingPlaceholder);
  if (nextHtml === web.html && nextCss === web.css && nextScript === (web.script ?? "")) {
    return web;
  }
  return {
    ...web,
    html: nextHtml,
    css: nextCss,
    ...(web.script !== undefined ? { script: nextScript } : {}),
  };
}

export function rewriteMotionBindingsApiUrls(
  mediaBindings: readonly MotionWebMediaBinding[],
  resolvedMap: Readonly<Record<string, string>>,
  pendingPlaceholder?: string,
): MotionWebMediaBinding[] {
  let changed = false;
  const next = mediaBindings.map((item) => {
    const replaced = replaceApiUrlsInText(item.src, resolvedMap, pendingPlaceholder);
    if (replaced === item.src) return item;
    changed = true;
    return { ...item, src: replaced };
  });
  return changed ? next : (mediaBindings as MotionWebMediaBinding[]);
}

async function blobToDataUri(blob: Blob): Promise<string> {
  if (typeof FileReader !== "undefined") {
    return new Promise<string>((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        if (typeof reader.result === "string") resolve(reader.result);
        else reject(new Error("Empty FileReader result"));
      };
      reader.onerror = () => reject(reader.error ?? new Error("FileReader failed"));
      reader.readAsDataURL(blob);
    });
  }
  const mime = blob.type || "application/octet-stream";
  const bytes = new Uint8Array(await blob.arrayBuffer());
  let binary = "";
  const chunkSize = 0x8000;
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return `data:${mime};base64,${btoa(binary)}`;
}

export async function blobToSandboxSafeEntry(
  blob: Blob,
  maxInlineImageBytes: number = MAX_INLINE_IMAGE_DATA_URI_BYTES,
): Promise<SandboxSafeAssetEntry | null> {
  if (!blob || blob.size <= 0) return null;
  if (blob.type.startsWith("image/") && blob.size <= maxInlineImageBytes) {
    const dataUrl = await blobToDataUri(blob);
    return { url: dataUrl };
  }
  const tokenUrl = `${PENDING_ASSET_DATA_URI}#od-blob=${nextSandboxBlobSeq++}`;
  return { url: tokenUrl, blob };
}

async function fetchSandboxSafeAsset(apiUrl: string): Promise<SandboxSafeAssetEntry | null> {
  const existing = resolvedAssetCache.get(apiUrl);
  if (existing) return existing;
  const inflight = inflightFetches.get(apiUrl);
  if (inflight) return inflight;

  const task = (async () => {
    try {
      let blob: Blob | null = null;
      if (parseAssetSource(apiUrl)) {
        const parentBlobUrl = await resolveMediaSource(apiUrl);
        if (!parentBlobUrl) return null;
        const resp = await fetch(parentBlobUrl);
        if (!resp.ok) return null;
        blob = await resp.blob();
      } else if (/^blob:https?:\/\//i.test(apiUrl)) {
        const resp = await fetch(apiUrl);
        if (!resp.ok) return null;
        blob = await resp.blob();
      } else {
        const resp = await fetch(apiUrl, { headers });
        if (!resp.ok) return null;
        blob = await resp.blob();
      }
      const entry = blob ? await blobToSandboxSafeEntry(blob) : null;
      if (!entry) return null;
      if (resolvedAssetCache.size >= MAX_CACHED_ASSETS) {
        const oldestKey = resolvedAssetCache.keys().next().value;
        if (oldestKey) resolvedAssetCache.delete(oldestKey);
      }
      resolvedAssetCache.set(apiUrl, entry);
      return entry;
    } catch {
      return null;
    } finally {
      inflightFetches.delete(apiUrl);
    }
  })();

  inflightFetches.set(apiUrl, task);
  return task;
}

export function useResolvedMotionApiAssets(
  web: MotionWebDoc | null | undefined,
  mediaBindings?: readonly MotionWebMediaBinding[],
): {
  resolvedWeb: MotionWebDoc | null | undefined;
  resolvedBindings: readonly MotionWebMediaBinding[];
  iframeBlobs: Readonly<Record<string, Blob>>;
} {
  const urls = useMemo(
    () => extractMotionApiAssetUrls(web, mediaBindings),
    [web?.html, web?.css, web?.script, mediaBindings],
  );
  const urlKey = urls.join("|");

  const [resolvedEntries, setResolvedEntries] = useState<Record<string, SandboxSafeAssetEntry>>(
    () => {
      const initial: Record<string, SandboxSafeAssetEntry> = {};
      for (const u of urls) {
        const cached = resolvedAssetCache.get(u);
        if (cached) initial[u] = cached;
      }
      return initial;
    },
  );

  useEffect(() => {
    if (urls.length === 0) return;
    let cancelled = false;

    const immediate: Record<string, SandboxSafeAssetEntry> = {};
    const missing: string[] = [];
    for (const u of urls) {
      const cached = resolvedAssetCache.get(u);
      if (cached) immediate[u] = cached;
      else missing.push(u);
    }
    if (Object.keys(immediate).length > 0) {
      setResolvedEntries((prev) => {
        let dirty = false;
        for (const [k, v] of Object.entries(immediate)) {
          if (prev[k]?.url !== v.url) {
            dirty = true;
            break;
          }
        }
        return dirty ? { ...prev, ...immediate } : prev;
      });
    }
    if (missing.length === 0) return;

    void Promise.all(
      missing.map(async (u) => [u, await fetchSandboxSafeAsset(u)] as const),
    ).then((pairs) => {
      if (cancelled) return;
      const updates: Record<string, SandboxSafeAssetEntry> = {};
      for (const [u, entry] of pairs) {
        if (entry) updates[u] = entry;
      }
      if (Object.keys(updates).length > 0) {
        setResolvedEntries((prev) => ({ ...prev, ...updates }));
      }
    });

    return () => {
      cancelled = true;
    };
  }, [urlKey]);

  const resolvedMap = useMemo(() => {
    const map: Record<string, string> = {};
    for (const u of urls) {
      const entry = resolvedEntries[u];
      if (entry) map[u] = entry.url;
    }
    return map;
  }, [urlKey, resolvedEntries]);

  const iframeBlobs = useMemo(() => {
    let out: Record<string, Blob> | null = null;
    for (const u of urls) {
      const entry = resolvedEntries[u];
      if (entry?.blob) {
        if (!out) out = {};
        out[entry.url] = entry.blob;
      }
    }
    return out ?? EMPTY_IFRAME_BLOBS;
  }, [urlKey, resolvedEntries]);

  const resolvedWeb = useMemo(() => {
    if (!web || urls.length === 0) return web;
    return rewriteMotionWebApiUrls(web, resolvedMap);
  }, [web, urlKey, resolvedMap]);

  const resolvedBindings = useMemo(() => {
    if (!mediaBindings || mediaBindings.length === 0 || urls.length === 0) {
      return mediaBindings ?? [];
    }
    return rewriteMotionBindingsApiUrls(mediaBindings, resolvedMap, "");
  }, [mediaBindings, urlKey, resolvedMap]);

  return { resolvedWeb, resolvedBindings, iframeBlobs };
}
