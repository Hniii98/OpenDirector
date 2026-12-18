import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useState,
  type ComponentProps,
  type ElementType,
} from "react";
import type {} from "../../desktop.ts";
import { errorMessage } from "../../backend/api.ts";
import {
  parseAssetSource,
  parseLinkedImportSource,
} from "../../backend/assetSource.ts";
import { creationClient, MEDIA_PRIORITY } from "../../backend/creationClient.ts";

export type AssetMediaState = "loading" | "ready" | "failed";
type Rendition = "original" | "canvas-thumbnail" | "playback";
const LARGE_VIDEO_BYTES = 64 * 1024 * 1024;

/** False for media inside a canvas node that is away from the viewport. */
export const AssetMediaActive = createContext(true);

const viewportCallbacks = new WeakMap<Element, (visible: boolean) => void>();
let viewportObserver: IntersectionObserver | undefined;

function observeViewport(element: Element, callback: (visible: boolean) => void) {
  // One observer serves every canvas node, including nearby off-screen nodes.
  viewportObserver ??= new IntersectionObserver(
    (entries) => {
      for (const entry of entries)
        viewportCallbacks.get(entry.target)?.(entry.isIntersecting);
    },
    { rootMargin: "160px" },
  );
  viewportCallbacks.set(element, callback);
  viewportObserver.observe(element);
  return () => {
    viewportObserver?.unobserve(element);
    viewportCallbacks.delete(element);
  };
}

export function useInViewport<T extends Element>() {
  const [element, setElement] = useState<T | null>(null);
  const [visible, setVisible] = useState(
    typeof IntersectionObserver === "undefined",
  );
  useEffect(
    () => (element ? observeViewport(element, setVisible) : undefined),
    [element],
  );
  return [setElement, visible] as const;
}

/** Resolves a media field for display. Inline and object URLs pass through.
 * Staged linked imports (`opendirector-import://...`) resolve to tokenized stream URLs.
 * Leaving the viewport cancels a read nothing else is waiting for. */
export function useAssetMedia(
  source: string | null | undefined,
  active?: boolean,
  rendition: Rendition = "original",
): { src?: string; state: AssetMediaState; error?: string; retry: (useWholeFile?: boolean) => void; streaming?: boolean } {
  const inherited = useContext(AssetMediaActive);
  const enabled = inherited && (active ?? true);
  const asset = parseAssetSource(source);
  const linkedImport = asset ? undefined : parseLinkedImportSource(source);
  const [loaded, setLoaded] = useState<{
    source: string;
    rendition: Rendition;
    src?: string;
    error?: string;
    streaming?: boolean;
  }>();
  const [attempt, setAttempt] = useState(0);
  const [wholeFileSource, setWholeFileSource] = useState<string>();
  const projectId = asset?.projectId ?? linkedImport?.projectId;
  const targetId = asset?.assetId ?? linkedImport?.importId;
  const targetKind = asset ? "asset" : linkedImport ? "import" : null;
  useEffect(() => {
    if (!projectId || !targetId || !targetKind || !enabled) return;
    const controller = new AbortController();
    const client = creationClient(projectId);
    const signal = controller.signal;
    const desktop = window.opendirectorDesktop;
    const stream = desktop?.videoPlayback;
    const current = targetKind === "asset" && rendition === "playback" && stream && wholeFileSource !== source
      ? client.snapshot?.assets.find((value) => value.id === targetId) : undefined;
    const pinned = stream && current && current.kind === "video" &&
      current.metadata.size >= LARGE_VIDEO_BYTES &&
      ["video/mp4", "video/webm"].includes(current.metadata.mimeType) ? current : undefined;
    const read = async () => {
      if (targetKind === "import") return { src: await client.streamUrl("import", targetId, signal) };
      if (pinned && stream) {
        const src = await stream(projectId, targetId, pinned.revision).catch(() => undefined);
        signal.throwIfAborted();
        if (src) return { src, streaming: true };
      }
      const src = rendition === "canvas-thumbnail"
        ? await client.thumbnailUrl(targetId, signal, "canvas")
        : await client.mediaUrl(targetId, { signal, priority: MEDIA_PRIORITY.visible });
      return { src, streaming: false };
    };
    void read().then((value) => {
        if (!signal.aborted) setLoaded({ source: source!, rendition, ...value });
      })
      .catch((error) => {
        if (
          !controller.signal.aborted &&
          !(error instanceof DOMException && error.name === "AbortError")
        ) {
          setLoaded({
            source: source!,
            rendition,
            error: errorMessage(error),
          });
        }
      });
    return () => controller.abort();
  }, [source, projectId, targetId, targetKind, enabled, attempt, rendition, wholeFileSource]);
  const retry = useCallback((useWholeFile = false) => {
    if (useWholeFile && source) setWholeFileSource(source);
    setLoaded(undefined);
    setAttempt((value) => value + 1);
  }, [source]);
  if (!asset && !linkedImport)
    return { src: source ?? undefined, state: "ready", retry };
  if (!loaded || loaded.source !== source || loaded.rendition !== rendition)
    return { state: "loading", retry };
  return loaded.src
    ? { src: loaded.src, state: "ready", retry, streaming: loaded.streaming }
    : { state: "failed", error: loaded.error, retry };
}

export function useAssetText(source: string | null | undefined): {
  text?: string;
  state: AssetMediaState;
} {
  const asset = parseAssetSource(source);
  const [loaded, setLoaded] = useState<{
    source: string;
    text?: string;
    failed?: boolean;
  }>();
  const projectId = asset?.projectId;
  const assetId = asset?.assetId;
  useEffect(() => {
    if (!projectId || !assetId) return;
    let cancelled = false;
    creationClient(projectId)
      .textContent(assetId)
      .then((text) => {
        if (!cancelled) setLoaded({ source: source!, text });
      })
      .catch(() => {
        if (!cancelled) setLoaded({ source: source!, failed: true });
      });
    return () => {
      cancelled = true;
    };
  }, [source, projectId, assetId]);
  if (!asset) return { state: source ? "failed" : "ready" };
  if (!loaded || loaded.source !== source) return { state: "loading" };
  return loaded.failed
    ? { state: "failed" }
    : { text: loaded.text, state: "ready" };
}

type MediaTag = "img" | "video" | "audio";

/** A media element whose source may be a saved asset or staged linked import.
 * Staged `opendirector-import://` URIs are never passed raw to the DOM element
 * so the browser never attempts an unsupported custom scheme load. */
export function AssetMedia<Tag extends MediaTag>({
  as,
  src,
  onResolveError,
  ...props
}: {
  as: Tag;
  src?: string;
  onResolveError?: (message: string) => void;
} & Omit<ComponentProps<Tag>, "src">) {
  const media = useAssetMedia(src);
  const isStagedImport = Boolean(parseLinkedImportSource(src));
  useEffect(() => {
    if (media.state === "failed" && onResolveError) {
      onResolveError(media.error ?? "");
    }
  }, [media.state, media.error, onResolveError]);
  const resolvedSrc = isStagedImport
    ? media.state === "ready"
      ? media.src
      : undefined
    : media.state === "failed"
      ? src
      : media.src;
  const Element = as as ElementType;
  return <Element {...props} src={resolvedSrc} />;
}
