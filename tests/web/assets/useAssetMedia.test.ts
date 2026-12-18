import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { build } from "esbuild";
import React, { act } from "react";
import { createRoot } from "react-dom/client";

type FakeNode = FakeElement | FakeText;

class FakeText {
  nodeType = 3;
  data: string;
  parentNode: FakeElement | null = null;
  ownerDocument: FakeDocument;
  constructor(data: string, ownerDocument: FakeDocument) {
    this.data = data;
    this.ownerDocument = ownerDocument;
  }
  get textContent() {
    return this.data;
  }
  set textContent(v: string) {
    this.data = v;
  }
  get nodeValue() {
    return this.data;
  }
  set nodeValue(v: string) {
    this.data = v;
  }
}

class FakeElement {
  nodeType = 1;
  tagName: string;
  namespaceURI = "http://www.w3.org/1999/xhtml";
  ownerDocument: FakeDocument;
  parentNode: FakeElement | null = null;
  childNodes: FakeNode[] = [];
  attributes = new Map<string, string>();
  style: Record<string, string> = {};
  listeners = new Map<string, Set<(e: unknown) => void>>();
  [key: string]: unknown;

  constructor(tagName: string, ownerDocument: FakeDocument) {
    this.tagName = tagName.toUpperCase();
    this.ownerDocument = ownerDocument;
  }
  get firstChild() {
    return this.childNodes[0] ?? null;
  }
  setAttribute(name: string, value: string) {
    this.attributes.set(name, String(value));
    if (name === "src") this.src = String(value);
  }
  getAttribute(name: string) {
    return this.attributes.get(name) ?? null;
  }
  removeAttribute(name: string) {
    this.attributes.delete(name);
    if (name === "src") delete this.src;
  }
  appendChild(child: FakeNode) {
    child.parentNode = this;
    this.childNodes.push(child);
    return child;
  }
  insertBefore(child: FakeNode, ref: FakeNode | null) {
    child.parentNode = this;
    const idx = ref ? this.childNodes.indexOf(ref) : -1;
    if (idx === -1) this.childNodes.push(child);
    else this.childNodes.splice(idx, 0, child);
    return child;
  }
  removeChild(child: FakeNode) {
    const idx = this.childNodes.indexOf(child);
    if (idx !== -1) this.childNodes.splice(idx, 1);
    child.parentNode = null;
    return child;
  }
  addEventListener(type: string, fn: (e: unknown) => void) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type)!.add(fn);
  }
  removeEventListener(type: string, fn: (e: unknown) => void) {
    this.listeners.get(type)?.delete(fn);
  }
  set textContent(value: string) {
    this.childNodes = value ? [new FakeText(value, this.ownerDocument)] : [];
  }
  get textContent() {
    return this.childNodes.map((c) => c.textContent).join("");
  }
}

class FakeDocument {
  nodeType = 9;
  documentElement: FakeElement;
  body: FakeElement;
  defaultView: unknown;
  constructor() {
    this.documentElement = new FakeElement("html", this);
    this.body = new FakeElement("body", this);
    this.documentElement.appendChild(this.body);
  }
  createElement(tag: string) {
    return new FakeElement(tag, this);
  }
  createElementNS(_ns: string, tag: string) {
    return new FakeElement(tag, this);
  }
  createTextNode(text: string) {
    return new FakeText(text, this);
  }
  createComment(text: string) {
    return new FakeText(text, this);
  }
  addEventListener() {}
  removeEventListener() {}
}

function installFakeDom() {
  const doc = new FakeDocument();
  const win = {
    document: doc,
    navigator: { language: "en-US" },
    addEventListener() {},
    removeEventListener() {},
    HTMLIFrameElement: class {},
  };
  doc.defaultView = win;
  const prevWindow = (globalThis as Record<string, unknown>).window;
  const prevDocument = (globalThis as Record<string, unknown>).document;
  const prevAct = (globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT;
  Object.assign(globalThis, {
    window: win,
    document: doc,
    IS_REACT_ACT_ENVIRONMENT: true,
  });
  return {
    doc,
    restore() {
      Object.assign(globalThis, {
        window: prevWindow,
        document: prevDocument,
        IS_REACT_ACT_ENVIRONMENT: prevAct,
      });
    },
  };
}

async function loadAssetMediaModule() {
  const cacheBase = path.resolve("node_modules/.cache");
  fs.mkdirSync(cacheBase, { recursive: true });
  const outDir = fs.mkdtempSync(path.join(cacheBase, "od-use-asset-media-"));
  const outFile = path.join(outDir, "useAssetMedia.mjs");
  await build({
    stdin: {
      contents: 'export * from "./apps/web/src/features/library/useAssetMedia.tsx"; export { creationClient } from "./apps/web/src/backend/creationClient.ts";',
      resolveDir: process.cwd(),
    },
    bundle: true,
    write: true,
    outfile: outFile,
    format: "esm",
    platform: "node",
    packages: "external",
  });
  const mod = await import(pathToFileURL(outFile).href);
  return {
    useAssetMedia: mod.useAssetMedia,
    creationClient: mod.creationClient,
    AssetMedia: mod.AssetMedia as React.ComponentType<Record<string, unknown>>,
    cleanup: () => fs.rmSync(outDir, { recursive: true, force: true }),
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

test("F1 AssetMedia: resolves opendirector-import:// to streamUrl, handles A->B abort, unmount, and 403 error without leaking raw URI", async () => {
  const dom = installFakeDom();
  const { AssetMedia, cleanup } = await loadAssetMediaModule();
  const prevFetch = globalThis.fetch;

  const pendingTokens: Array<{
    targetId: string;
    signal?: AbortSignal;
    d: ReturnType<typeof deferred<Response>>;
  }> = [];

  globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (url.includes("/linked-media/stream-token")) {
      const parsedBody = JSON.parse(String(init?.body ?? "{}")) as { targetId: string };
      const d = deferred<Response>();
      pendingTokens.push({ targetId: parsedBody.targetId, signal: init?.signal ?? undefined, d });
      return d.promise;
    }
    throw new Error(`Unexpected fetch: ${url}`);
  }) as typeof fetch;

  const container = dom.doc.createElement("div");
  dom.doc.body.appendChild(container);
  const root = createRoot(container as unknown as Element);

  try {
    // 1. Mount with staged import A -> raw opendirector-import:// must NEVER appear on <video>
    await act(async () => {
      root.render(
        React.createElement(AssetMedia, {
          as: "video",
          src: "opendirector-import://p1/imp-a",
        }),
      );
    });
    const videoEl = container.childNodes[0] as FakeElement;
    assert.equal(videoEl.tagName, "VIDEO");
    assert.equal(videoEl.getAttribute("src"), null);
    assert.equal(pendingTokens.length, 1);
    assert.equal(pendingTokens[0].targetId, "imp-a");

    // 2. Switch to staged import B before A resolves -> A is aborted; B resolves; late A does NOT overwrite B
    await act(async () => {
      root.render(
        React.createElement(AssetMedia, {
          as: "video",
          src: "opendirector-import://p1/imp-b",
        }),
      );
    });
    assert.equal(pendingTokens[0].signal?.aborted, true);
    assert.equal(pendingTokens.length, 2);
    assert.equal(pendingTokens[1].targetId, "imp-b");

    await act(async () => {
      pendingTokens[1].d.resolve(
        new Response(JSON.stringify({ token: "tok-b", expiresAt: "2030-01-01T00:00:00Z" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await pendingTokens[1].d.promise;
    });
    assert.equal(
      videoEl.getAttribute("src"),
      "/api/creation/projects/p1/linked-media/imports/imp-b/content?stream_token=tok-b",
    );

    // Late resolution of A must NOT overwrite B
    await act(async () => {
      pendingTokens[0].d.resolve(
        new Response(JSON.stringify({ token: "tok-a-late", expiresAt: "2030-01-01T00:00:00Z" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await pendingTokens[0].d.promise;
    });
    assert.equal(
      videoEl.getAttribute("src"),
      "/api/creation/projects/p1/linked-media/imports/imp-b/content?stream_token=tok-b",
    );

    // 3. 403 permission error on staged import C -> fails cleanly, calls onResolveError, never sets raw opendirector-import://
    const resolveErrors: string[] = [];
    await act(async () => {
      root.render(
        React.createElement(AssetMedia, {
          as: "video",
          src: "opendirector-import://p1/imp-c",
          onResolveError: (msg: string) => resolveErrors.push(msg),
        }),
      );
    });
    assert.equal(pendingTokens.length, 3);
    await act(async () => {
      pendingTokens[2].d.resolve(
        new Response(JSON.stringify({ detail: "Access denied", code: "source_access_denied" }), {
          status: 403,
          headers: { "Content-Type": "application/json" },
        }),
      );
      await pendingTokens[2].d.promise;
    });
    assert.equal(videoEl.getAttribute("src"), null);
    assert.equal(resolveErrors.length, 1);
    assert.match(resolveErrors[0], /Access denied/);

    // 4. Unmount while D is pending -> aborts signal and late resolve causes no error
    await act(async () => {
      root.render(
        React.createElement(AssetMedia, {
          as: "video",
          src: "opendirector-import://p1/imp-d",
        }),
      );
    });
    assert.equal(pendingTokens.length, 4);
    await act(async () => {
      root.unmount();
    });
    assert.equal(pendingTokens[3].signal?.aborted, true);
    pendingTokens[3].d.resolve(
      new Response(JSON.stringify({ token: "tok-d", expiresAt: "2030-01-01T00:00:00Z" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await Promise.resolve();

    // 5. Ordinary HTTPS/blob URLs pass through untouched
    const container2 = dom.doc.createElement("div");
    dom.doc.body.appendChild(container2);
    const root2 = createRoot(container2 as unknown as Element);
    await act(async () => {
      root2.render(
        React.createElement(AssetMedia, {
          as: "img",
          src: "https://example.com/poster.png",
        }),
      );
    });
    const imgEl = container2.childNodes[0] as FakeElement;
    assert.equal(imgEl.getAttribute("src"), "https://example.com/poster.png");
    await act(async () => {
      root2.unmount();
    });
  } finally {
    globalThis.fetch = prevFetch;
    dom.restore();
    cleanup();
  }
});

test("linked video playback pins the desktop revision and retries through a stream without loading the whole file", async () => {
  const dom = installFakeDom();
  const { useAssetMedia, creationClient, cleanup } = await loadAssetMediaModule();
  const root = createRoot(dom.doc.createElement("div") as unknown as Element);
  const calls: unknown[][] = [];
  Object.assign(window, { opendirectorDesktop: {
    videoPlayback: async (...args: unknown[]) => {
      calls.push(args);
      return "opendirector://app/_video/signed";
    },
  } });
  const client = creationClient("project");
  client.snapshot = { assets: [{
    id: "clip", revision: 7, kind: "video", storage: { kind: "linked" },
    metadata: { size: 10 * 1024 ** 3, mimeType: "video/mp4" },
  }] };
  client.streamUrl = async (kind: string, id: string) => {
    calls.push([kind, id]);
    return "/stream";
  };
  let media: ReturnType<typeof useAssetMedia>;
  function Player() {
    media = useAssetMedia("opendirector-asset://project/clip", true, "playback");
    return null;
  }
  try {
    await act(async () => root.render(React.createElement(Player)));
    assert.equal(media.src, "opendirector://app/_video/signed");
    assert.equal(media.streaming, true);
    await act(async () => media.retry(true));
    assert.equal(media.src, "/stream");
    assert.deepEqual(calls, [["project", "clip", 7], ["asset", "clip"]]);
  } finally {
    await act(async () => root.unmount());
    dom.restore();
    cleanup();
  }
});
