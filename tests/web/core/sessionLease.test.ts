import assert from "node:assert/strict";
import test from "node:test";
test("a write rejected for a lapsed lease renews it and is resent once", async () => {
  const { request, setLeaseRecovery } = await import("../../../apps/web/src/backend/api.ts");
  const original = globalThis.fetch;
  const calls: string[] = [];
  const renewed: string[] = [];
  const expired = () =>
    new Response(JSON.stringify({ detail: "会话已过期", code: "session_expired" }), { status: 409 });
  try {
    let answers = [expired(), new Response(JSON.stringify({ status: "applied" }), { status: 200 })];
    globalThis.fetch = (async (url: string) => {
      calls.push(String(url));
      return answers.shift()!;
    }) as typeof fetch;
    setLeaseRecovery(async (projectId) => {
      renewed.push(projectId);
      return true;
    });
    assert.deepEqual(await request("/creation/projects/p1/commands", { method: "POST", body: "{}" }), {
      status: "applied",
    });
    assert.deepEqual(renewed, ["p1"]);
    assert.deepEqual(calls, ["/api/creation/projects/p1/commands", "/api/creation/projects/p1/commands"]);

    // A second rejection after renewing is reported, not retried forever.
    answers = [expired(), expired()];
    await assert.rejects(request("/creation/projects/p1/commands", { method: "POST" }), { code: "session_expired" });
    assert.equal(renewed.length, 2);

    // A renewal the server refuses (another window took the project) surfaces the original error.
    setLeaseRecovery(async () => false);
    answers = [expired()];
    await assert.rejects(request("/creation/projects/p1/commands", { method: "POST" }), { code: "session_expired" });

    // Paths outside a project, and other 409s, are never renewed.
    setLeaseRecovery(async (projectId) => {
      renewed.push(projectId);
      return true;
    });
    answers = [expired()];
    await assert.rejects(request("/creation/sessions/s1", { method: "PUT" }), { code: "session_expired" });
    answers = [new Response(JSON.stringify({ code: "revision_conflict" }), { status: 409 })];
    await assert.rejects(request("/creation/projects/p1/commands", { method: "POST" }), { code: "revision_conflict" });
    assert.equal(renewed.length, 2);
  } finally {
    globalThis.fetch = original;
    setLeaseRecovery(undefined);
  }
});

test("taking ownership waits for the old window to confirm saving before returning edit", async () => {
  const { takeEditingOwnership } = await import("../../../apps/web/src/backend/editSession.ts");
  const original = globalThis.fetch;
  const calls: { method: string; url: string }[] = [];
  let polls = 0;
  try {
    globalThis.fetch = (async (url: string, options?: RequestInit) => {
      calls.push({ method: options?.method ?? "GET", url: String(url) });
      if (String(url).endsWith("/projects/p-handoff/edit-session"))
        return Response.json({ mode: "preview", handoff: { id: "h-1", status: "pending" } });
      if (String(url).endsWith("/edit-session/handoffs/h-1")) {
        polls += 1;
        return Response.json({ id: "h-1", status: polls < 2 ? "pending" : "applied" });
      }
      throw new Error(`Unexpected request ${url}`);
    }) as typeof fetch;
    assert.deepEqual(await takeEditingOwnership("p-handoff"), { mode: "edit" });
    assert.equal(polls, 2);
    assert.deepEqual(
      calls.map((call) => `${call.method} ${call.url}`),
      [
        "POST /api/creation/projects/p-handoff/edit-session",
        "GET /api/creation/projects/p-handoff/edit-session/handoffs/h-1",
        "GET /api/creation/projects/p-handoff/edit-session/handoffs/h-1",
      ],
    );
  } finally {
    globalThis.fetch = original;
  }
});

test("a rejected handoff reports the reason and leaves editing in preview", async () => {
  const { takeEditingOwnership } = await import("../../../apps/web/src/backend/editSession.ts");
  const original = globalThis.fetch;
  const calls: string[] = [];
  try {
    globalThis.fetch = (async (url: string, options?: RequestInit) => {
      calls.push(`${options?.method ?? "GET"} ${String(url)}`);
      if (String(url).endsWith("/projects/p-rejected/edit-session"))
        return Response.json({ mode: "preview", handoff: { id: "h-2", status: "pending" } });
      if (String(url).endsWith("/edit-session/handoffs/h-2") && (options?.method ?? "GET") === "GET")
        return Response.json({ id: "h-2", status: "rejected", reason: "save_failed" });
      if (String(url).endsWith("/edit-session/handoffs/h-2") && options?.method === "DELETE")
        return Response.json({ ok: true });
      throw new Error(`Unexpected request ${url}`);
    }) as typeof fetch;
    await assert.rejects(takeEditingOwnership("p-rejected"), (error: unknown) => {
      const value = error as { code?: string; status?: number; details?: { reason?: string } };
      return value.code === "edit_handoff_save_failed" && value.status === 409 &&
        value.details?.reason === "save_failed";
    });
    assert.ok(calls.includes("DELETE /api/creation/projects/p-rejected/edit-session/handoffs/h-2"));
  } finally {
    globalThis.fetch = original;
  }
});

test("repeated takeover requests in one window share one handoff", async () => {
  const { takeEditingOwnership } = await import("../../../apps/web/src/backend/editSession.ts");
  const original = globalThis.fetch;
  let posts = 0;
  try {
    globalThis.fetch = (async (url: string, options?: RequestInit) => {
      if (String(url).endsWith("/projects/p-shared/edit-session")) {
        posts += 1;
        return Response.json({ mode: "preview", handoff: { id: "h-3", status: "pending" } });
      }
      if (String(url).endsWith("/edit-session/handoffs/h-3"))
        return Response.json({ id: "h-3", status: "applied" });
      throw new Error(`Unexpected request ${url} ${options?.method ?? "GET"}`);
    }) as typeof fetch;
    const [first, second] = await Promise.all([
      takeEditingOwnership("p-shared"),
      takeEditingOwnership("p-shared"),
    ]);
    assert.deepEqual(first, { mode: "edit" });
    assert.deepEqual(second, { mode: "edit" });
    assert.equal(posts, 1);
  } finally {
    globalThis.fetch = original;
  }
});
