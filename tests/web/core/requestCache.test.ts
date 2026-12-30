import assert from "node:assert/strict";
import test from "node:test";
import {
  CACHE_MAX_AGE_MS,
  cachedRequest,
  invalidateCached,
  peekCached,
  prefetchRequest,
} from "../../../apps/web/src/backend/requestCache.ts";
import { PriorityLimiter } from "../../../apps/web/src/backend/priorityLimiter.ts";
import { ApiError, backgroundRead, backgroundReads, coverRead, json, storageRequest } from "../../../apps/web/src/backend/api.ts";

// Request Cache
{
  const tick = (ms = 2) => new Promise((resolve) => setTimeout(resolve, ms));

  test("Request Cache — cachedRequest", async () => {
    // a repeated read is served from the cache
    {
      let reads = 0;
      const read = async () => ++reads;
      assert.equal(await cachedRequest("read:once", read), 1);
      assert.equal(await cachedRequest("read:once", read), 1);
      assert.equal(reads, 1);
    }
    // fresh skips the cached value and replaces it
    {
      let reads = 0;
      const read = async () => ++reads;
      await cachedRequest("read:fresh", read);
      assert.equal(await cachedRequest("read:fresh", read, { fresh: true }), 2);
      assert.equal(await cachedRequest("read:fresh", read), 2);
      assert.equal(peekCached("read:fresh"), 2);
    }
    // an entry older than maxAgeMs is read again
    {
      let reads = 0;
      const read = async () => ++reads;
      await cachedRequest("read:age", read, { maxAgeMs: 0 });
      await tick();
      assert.equal(await cachedRequest("read:age", read, { maxAgeMs: 0 }), 2);
    }
    // the default age keeps a value available for a reopen
    {
      await cachedRequest("read:default", async () => "value");
      assert.equal(CACHE_MAX_AGE_MS, 30_000);
      assert.equal(peekCached("read:default"), "value");
    }
    // concurrent readers share one request
    {
      let reads = 0;
      let release: (value: string) => void = () => {};
      const read = () => {
        reads += 1;
        return new Promise<string>((resolve) => (release = resolve));
      };
      const first = cachedRequest("read:shared", read);
      const second = cachedRequest("read:shared", read);
      release("shared");
      assert.deepEqual(await Promise.all([first, second]), ["shared", "shared"]);
      assert.equal(reads, 1);
    }
  });

  test("Request Cache — invalidate drops every key under the prefix", async () => {
    // invalidate drops every key under the prefix
    {
      await cachedRequest("library:items?kind=asset", async () => "assets");
      await cachedRequest("library:subjects:", async () => "subjects");
      await cachedRequest("workspace:projects", async () => "projects");
      invalidateCached("library:");
      assert.equal(peekCached("library:items?kind=asset"), undefined);
      assert.equal(peekCached("library:subjects:"), undefined);
      assert.equal(peekCached("workspace:projects"), "projects");
    }
    // a failed read is not cached
    {
      let calls = 0;
      const read = async () => {
        calls += 1;
        if (calls === 1) throw new Error("offline");
        return "recovered";
      };
      await assert.rejects(cachedRequest("read:failure", read), /offline/);
      assert.equal(await cachedRequest("read:failure", read), "recovered");
      assert.equal(calls, 2);
    }
    // prefetch warms the cache and ignores a failure
    {
      prefetchRequest("prefetch:value", async () => "warm");
      await tick();
      assert.equal(peekCached("prefetch:value"), "warm");

      assert.doesNotThrow(() =>
        prefetchRequest("prefetch:failure", async () => {
          throw new Error("offline");
        }),
      );
      await tick();
      assert.equal(peekCached("prefetch:failure"), undefined);
    }
    // prefetch leaves a fresh entry alone
    {
      let reads = 0;
      const read = async () => ++reads;
      prefetchRequest("prefetch:existing", read);
      await tick();
      prefetchRequest("prefetch:existing", read);
      await tick();
      assert.equal(reads, 1);
    }
  });
}

// Priority Limiter
{
  const tick = () => new Promise((resolve) => setTimeout(resolve));

  function gate() {
    let resolve!: () => void;
    const promise = new Promise<void>((done) => {
      resolve = done;
    });
    return { promise, resolve };
  }

  test("slow canvas covers leave room for metadata and respect the shared media limit", async () => {
    const slow = gate();
    const started: string[] = [];
    const hold = (name: string) => async () => {
      started.push(name);
      await slow.promise;
    };
    const controller = new AbortController();
    const first = coverRead(hold("cover"));
    const cancelled = coverRead(hold("cancelled"), controller.signal);
    const next = coverRead(hold("next"));
    controller.abort();
    await assert.rejects(cancelled, { name: "AbortError" });
    await tick();
    const history = backgroundRead(hold("history"));
    const references = backgroundRead(hold("references"));
    await tick();
    const media = [backgroundReads.run(hold("image")), backgroundReads.run(hold("video"))];
    try {
      await tick();
      assert.deepEqual(started, ["cover", "history", "image"]);
    } finally {
      slow.resolve();
      await Promise.all([first, next, history, references, ...media]);
    }
    assert.deepEqual(started.sort(), ["cover", "history", "image", "next", "references", "video"]);
  });

  test("Priority Limiter — reads stay within the limit and urgent work starts first", async () => {
    // reads stay within the limit and urgent work starts first
    {
      const limiter = new PriorityLimiter(1);
      const blocker = gate();
      const order: string[] = [];
      const run = (name: string, priority: number, key?: string) =>
        limiter.run(async () => {
          order.push(name);
        }, { priority, key });
      const first = limiter.run(() => blocker.promise);
      const reads = [run("visible-1", 1), run("visible-2", 1, "two"), run("action", 0)];
      limiter.prioritize("two", 0);
      await tick();
      assert.deepEqual(order, []);
      blocker.resolve();
      await Promise.all([first, ...reads]);
      assert.deepEqual(order, ["action", "visible-2", "visible-1"]);
    }
    // a cancelled queued read never starts and frees its place
    {
      const limiter = new PriorityLimiter(1);
      const blocker = gate();
      const controller = new AbortController();
      let started = false;
      const first = limiter.run(() => blocker.promise);
      const cancelled = limiter.run(async () => {
        started = true;
      }, { signal: controller.signal });
      const next = limiter.run(async () => "next");
      controller.abort();
      await assert.rejects(cancelled, { name: "AbortError" });
      blocker.resolve();
      await first;
      assert.equal(await next, "next");
      assert.equal(started, false);
    }
    // a failed read releases its slot
    {
      const limiter = new PriorityLimiter(1);
      await assert.rejects(limiter.run(async () => {
        throw new Error("failed");
      }));
      assert.equal(await limiter.run(async () => "after"), "after");
    }
  });
}

// Storage Request
{
  test("Storage Request — storageRequest", async () => {
    // lock retries replay identical command bytes and stop after three attempts
    {
      const original = globalThis.fetch;
      const bodies: string[] = [];
      const command = {
        commandId: crypto.randomUUID(),
        type: "creation.batch",
        payload: {},
      };
      globalThis.fetch = async (_url, options) => {
        bodies.push(options!.body as string);
        return Response.json(
          { detail: "busy", code: "storage_busy" },
          { status: 409 },
        );
      };
      try {
        await assert.rejects(
          storageRequest("/test", json("POST", command)),
          (error: unknown) =>
            error instanceof ApiError && error.code === "storage_busy",
        );
        assert.equal(bodies.length, 3);
        assert.ok(bodies.every((body) => body === JSON.stringify(command)));
      } finally {
        globalThis.fetch = original;
      }
    }
    // a transient lock recovers without exposing a save error
    {
      const original = globalThis.fetch;
      let calls = 0;
      globalThis.fetch = async () =>
        ++calls === 1
          ? Response.json({ detail: "busy", code: "storage_busy" }, { status: 409 })
          : Response.json({ status: "applied" });
      try {
        assert.deepEqual(await storageRequest("/test"), { status: "applied" });
        assert.equal(calls, 2);
      } finally {
        globalThis.fetch = original;
      }
    }
    // version conflicts, disk failures and unknown delivery are never auto-retried
    {
      const original = globalThis.fetch;
      try {
        for (const [status, code] of [
          [409, "revision_conflict"],
          [409, "command_conflict"],
          [503, "storage_unavailable"],
          [409, "operation_rejected"],
        ] as const) {
          let calls = 0;
          globalThis.fetch = async () => {
            calls++;
            return Response.json({ detail: code, code }, { status });
          };
          await assert.rejects(storageRequest("/test"));
          assert.equal(calls, 1);
        }
        let calls = 0;
        globalThis.fetch = async () => {
          calls++;
          throw new TypeError("connection lost");
        };
        await assert.rejects(storageRequest("/test"));
        assert.equal(calls, 1);
      } finally {
        globalThis.fetch = original;
      }
    }
    // cancelling a lock retry prevents its next request
    {
      const original = globalThis.fetch;
      const controller = new AbortController();
      let calls = 0;
      globalThis.fetch = async () => {
        calls++;
        return Response.json(
          { detail: "busy", code: "storage_busy" },
          { status: 409 },
        );
      };
      try {
        const pending = storageRequest("/test", { signal: controller.signal });
        const rejection = assert.rejects(
          pending,
          (error: unknown) => error === controller.signal.reason,
        );
        setTimeout(() => controller.abort(), 10);
        await rejection;
        assert.equal(calls, 1);
      } finally {
        globalThis.fetch = original;
      }
    }
  });
}
