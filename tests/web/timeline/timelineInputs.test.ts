import assert from "node:assert/strict";
import test from "node:test";
import { TimelineInputs, timelineInputs } from "../../../apps/web/src/backend/timelineInputs.ts";
import type { TimelineDocument } from "../../../apps/web/src/contracts/generated.ts";

const editor = {
  id: "timeline", revision: 3, data: { tracks: [{ clips: [
    { id: "c", resource: { asset: { assetId: "video" } } },
    { id: "d", resource: { asset: { assetId: "managed" } } },
  ] }] },
} as unknown as TimelineDocument;

test("large verified media uses exact exclusive ranges and one publication id", async (t) => {
  const signal = new AbortController().signal;
  const total = 10 * 1024 ** 3;
  const requests: string[] = [];
  const base = "/api/creation/projects/p/linked-media/renders/cmd";
  t.mock.method(globalThis, "fetch", async (url: string, options: RequestInit) => {
    requests.push(url);
    if (url === base) return Response.json({ status: "ready", sizes: { video: total } });
    if (url.endsWith("/finish")) return Response.json(null);
    assert.equal(url, base + "/inputs/video");
    assert.equal(new Headers(options.headers).get("Range"), `bytes=${total - 3}-${total - 1}`);
    return new Response("end", { status: 206, headers: {
      "Content-Range": `bytes ${total - 3}-${total - 1}/${total}`,
    } });
  });
  const inputs = new TimelineInputs("p", "cmd", editor);
  await inputs.begin(signal, () => {});
  const source = inputs.source("c", signal)!;
  assert.equal(source.getSize(), total);
  assert.equal(await new Response(await source.read(total - 3, total)).text(), "end");
  assert.equal(inputs.source("d", signal), undefined);
  assert.throws(() => inputs.source("foreign", signal));
  await inputs.finish(signal);
  assert.deepEqual(requests, [base, base + "/inputs/video", base + "/finish"]);
});

test("an unverified 200 response must never feed the renderer", async (t) => {
  const inputs = new TimelineInputs("p", "cmd", editor);
  const signal = new AbortController().signal;
  t.mock.method(globalThis, "fetch", async () => Response.json({ status: "ready", sizes: { video: 30 } }));
  await inputs.begin(signal, () => {});
  await assert.rejects(inputs.source("c", signal)!.read(1, 10));
});

test("abort while starting releases only after the server has accepted the operation", async (t) => {
  const controller = new AbortController();
  const inputs = new TimelineInputs("p", "cmd", editor);
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (_url: string, options: RequestInit) => {
    calls.push(options.method!);
    if (options.method === "POST") {
      controller.abort();
      assert.notEqual(options.signal, controller.signal);
    }
    return Response.json({ status: "ready", sizes: { video: 30 } });
  });
  await assert.rejects(inputs.begin(controller.signal, () => {}), { name: "AbortError" });
  assert.deepEqual(calls, ["POST", "DELETE"]);
});

test("timelineInputs activates without confirmMedia bridge and fails closed on render_unpinned", async (t) => {
  const inputs = timelineInputs("p", "cmd", editor);
  assert.ok(inputs instanceof TimelineInputs);
  const calls: string[] = [];
  t.mock.method(globalThis, "fetch", async (_url: string, options: RequestInit) => {
    calls.push(options.method!);
    if (options.method === "POST")
      return Response.json(
        { code: "render_unpinned", detail: "Consolidate first." },
        { status: 409 },
      );
    return Response.json(null);
  });
  await assert.rejects(inputs.begin(new AbortController().signal, () => {}), {
    code: "render_unpinned",
  });
  assert.deepEqual(calls, ["POST", "DELETE"]);
});

test("bare 404 from non-desktop server without render routes skips pinning", async (t) => {
  const inputs = new TimelineInputs("p", "cmd", editor);
  t.mock.method(globalThis, "fetch", async () =>
    Response.json({ detail: "Not Found" }, { status: 404 }),
  );
  await inputs.begin(new AbortController().signal, () => {});
  assert.equal(inputs.source("c", new AbortController().signal), undefined);
});
