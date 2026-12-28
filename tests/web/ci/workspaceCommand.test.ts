import assert from "node:assert/strict";
import test from "node:test";
import { sendWorkspaceCommand, type WorkspaceCommandReceipt } from "../../browser/support/workspaceCommand.mjs";

function fixture(receipts: WorkspaceCommandReceipt[]) {
  const events: string[] = [];
  const expectedVersions: unknown[][] = [];
  let revision = 0;
  let callIndex = 0;
  const waitSaveIdle = async () => {
    events.push("wait");
  };
  const readProject = async () => {
    revision += 1;
    events.push(`read:${revision}`);
    return {
      canvasItems: [{ id: "item-1", revision }],
    };
  };
  const call = async (_path: string, body: Record<string, unknown>) => {
    callIndex += 1;
    events.push(`call:${callIndex}`);
    expectedVersions.push(body.expectedVersions as unknown[]);
    assert.equal(typeof body.commandId, "string");
    return receipts[callIndex - 1]!;
  };
  return {
    events,
    expectedVersions,
    send: (overrides: Record<string, unknown> = {}) =>
      sendWorkspaceCommand({
        projectId: "project-1",
        type: "history.undo",
        payload: { targetCommandId: "command-1" },
        itemId: "item-1",
        call,
        readProject,
        waitSaveIdle,
        newCommandId: () => `command-${events.length}`,
        ...overrides,
      }),
  };
}

test("workspace command waits for saves and retries revision_conflict with a fresh revision", async () => {
  const { events, expectedVersions, send } = fixture([
    {
      status: "rejected",
      issues: [{ code: "revision_conflict", objectId: "item-1" }],
    },
    { status: "applied", issues: [] },
  ]);

  const receipt = await send();

  assert.equal(receipt.status, "applied");
  assert.deepEqual(events, ["wait", "read:1", "call:1", "wait", "read:2", "call:2"]);
  assert.deepEqual(expectedVersions, [
    [{ objectType: "canvas_item", id: "item-1", revision: 1 }],
    [{ objectType: "canvas_item", id: "item-1", revision: 2 }],
  ]);
});

test("workspace command fails immediately for any issue other than revision_conflict", async () => {
  const { events, send } = fixture([
    {
      status: "rejected",
      issues: [
        { code: "revision_conflict", objectId: "item-1" },
        { code: "invalid_input", message: "bad history target" },
      ],
    },
  ]);

  await assert.rejects(send(), /history\.undo receipt issues: .*invalid_input/);
  assert.deepEqual(events, ["wait", "read:1", "call:1"]);
});

test("workspace command does not retry revision_conflict for another object", async () => {
  const { events, send } = fixture([
    {
      status: "rejected",
      issues: [{ code: "revision_conflict", objectId: "other-item" }],
    },
  ]);

  await assert.rejects(send(), /history\.undo receipt issues: .*other-item/);
  assert.deepEqual(events, ["wait", "read:1", "call:1"]);
});

test("workspace command does not retry a non-rejected status", async () => {
  const { events, send } = fixture([
    {
      status: "accepted",
      issues: [{ code: "revision_conflict", objectId: "item-1" }],
    },
  ]);

  await assert.rejects(send(), /history\.undo receipt issues: .*revision_conflict/);
  assert.deepEqual(events, ["wait", "read:1", "call:1"]);
});

test("workspace command fails after bounded revision_conflict retries", async () => {
  const rejected = {
    status: "rejected",
    issues: [{ code: "revision_conflict", objectId: "item-1" }],
  };
  const { events, send } = fixture([rejected, rejected, rejected]);

  await assert.rejects(send({ maxAttempts: 3 }), /history\.undo receipt issues: .*revision_conflict/);
  assert.deepEqual(events, ["wait", "read:1", "call:1", "wait", "read:2", "call:2", "wait", "read:3", "call:3"]);
});

test("workspace command without an item waits for saves but sends no expected versions", async () => {
  const { events, expectedVersions, send } = fixture([
    { status: "applied", issues: [] },
  ]);

  await send({ itemId: undefined, type: "creation.batch" });

  assert.deepEqual(events, ["wait", "call:1"]);
  assert.deepEqual(expectedVersions, [[]]);
});

test("workspace command requires the affected item before sending", async () => {
  const { events, send } = fixture([]);

  await assert.rejects(
    send({ itemId: "missing" }),
    /history\.undo requires existing canvas item missing/,
  );
  assert.deepEqual(events, ["wait", "read:1"]);
});
