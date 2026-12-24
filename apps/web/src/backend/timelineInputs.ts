import type { AssetRef, TimelineDocument } from "../contracts/generated.ts";
import { ApiError, headers, json, request, responseError } from "./api.ts";
import { tNow } from "../i18n/messages.ts";

type Status =
  | { status: "managed" }
  | { status: "verifying"; bytesRead: number; total: number }
  | { status: "ready"; sizes: Record<string, number> };

export class TimelineInputs {
  private path: string;
  private sizes?: Record<string, number>;
  private clips = new Map<string, string>();
  private attached = false;

  private editor: TimelineDocument;

  constructor(project: string, command: string, editor: TimelineDocument) {
    this.editor = editor;
    this.path = `/creation/projects/${project}/linked-media/renders/${command}`;
    for (const track of editor.data.tracks)
      for (const clip of track.clips) this.clips.set(clip.id, clip.resource.asset.assetId);
  }

  async begin(signal: AbortSignal, progress: (fraction: number) => void) {
    try {
      signal.throwIfAborted();
      let state = await request<Status>(this.path, json("POST", {
        editorId: this.editor.id, revision: this.editor.revision,
      }));
      signal.throwIfAborted();
      while (state.status === "verifying") {
        progress(state.bytesRead / state.total);
        await new Promise((resolve) => setTimeout(resolve, 200));
        signal.throwIfAborted();
        state = await request<Status>(this.path, { signal });
      }
      if (state.status === "ready") {
        signal.throwIfAborted();
        if (globalThis.window && typeof window.confirm === "function" && !window.confirm(tNow("canvas.linked.confirmExport")))
          throw new DOMException(tNow("canvas.linked.cancelled"), "AbortError");
        this.sizes = state.sizes;
      } else if (state.status !== "managed") throw new Error(tNow("timeline.error.videoExportFailed"));
    } catch (error) {
      if (error instanceof ApiError && error.status === 404 && error.code === "operation_rejected") return;
      await this.release();
      throw error;
    }
  }

  source(clipId: string, signal: AbortSignal) {
    if (!this.sizes) return;
    const asset = this.clips.get(clipId);
    if (!asset) throw new Error(tNow("errors.backend.timelineSourceMissing"));
    const size = this.sizes[asset];
    if (!size) return;
    const url = `/api${this.path}/inputs/${asset}`;
    const range = async (start: number, end: number) => {
      const response = await fetch(url, {
        signal, cache: "no-store",
        headers: { ...headers, Range: `bytes=${start}-${end - 1}` },
      });
      if (!response.ok) throw await responseError(response);
      if (response.status !== 206 || !response.body ||
          response.headers.get("Content-Range") !== `bytes ${start}-${end - 1}/${size}`)
        throw new Error(tNow("timeline.error.videoExportFailed"));
      return response;
    };
    return {
      key: url,
      image: () => range(0, size),
      getSize: () => size,
      read: async (start: number, end: number) => (await range(start, end)).body!,
    };
  }

  async finish(signal: AbortSignal) {
    if (this.sizes) await request(this.path + "/finish", { method: "POST", signal });
  }

  async attach(ref: AssetRef) {
    if (!this.sizes || this.attached) return;
    await request(this.path + "/output", json("POST", ref));
    this.attached = true;
  }

  async release() {
    await request(this.path, { method: "DELETE" }).catch(() => {});
  }
}

export function timelineInputs(project: string, command: string, editor: TimelineDocument) {
  return new TimelineInputs(project, command, editor);
}
