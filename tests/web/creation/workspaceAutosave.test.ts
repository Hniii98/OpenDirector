import assert from "node:assert/strict";
import test from "node:test";
import projectFixture from "../../fixtures/creation-project.json" with { type: "json" };
import { assetSource } from "../../../apps/web/src/backend/assetSource.ts";
import {
  CreationClient,
  CreationCommandError,
  type CreationOperation,
} from "../../../apps/web/src/backend/creationClient.ts";
import { CreationEditorSession } from "../../../apps/web/src/backend/creationEditorSession.ts";
import { CreationProjection } from "../../../apps/web/src/backend/creationProjection.ts";
import type {
  CommandReceipt,
  EditorDocument,
  ObjectVersion,
  ProjectSnapshot,
} from "../../../apps/web/src/contracts/generated.ts";
import { sameCanvasContent } from "../../../apps/web/src/features/canvas/history.ts";
import { SaveQueue } from "../../../apps/web/src/features/canvas/saveQueue.ts";
import {
  canRunScheduledAutosave,
  enqueueWorkspaceSave,
  installRefreshedProjection,
} from "../../../apps/web/src/features/canvas/workspace/autosave.ts";
import type { CanvasDocument } from "../../../apps/web/src/features/providers/model.ts";

type TimelineDocument = Extract<EditorDocument, { kind: "timeline" }>;
type PendingSave = { snapshot: CanvasDocument; saveView: boolean };

function timelineFixture() {
  const base = structuredClone(projectFixture) as ProjectSnapshot;
  const original = base.editorDocuments.find(
    (doc): doc is TimelineDocument => doc.kind === "timeline",
  )!;
  const font = base.assets.find((asset) => asset.kind === "file")!;
  const source = base.assets.find((asset) => asset.kind === "text")!;
  const ref = (asset: typeof font) => ({
    assetId: asset.id,
    revision: asset.revision,
    fingerprint: asset.fingerprint,
    kind: asset.kind,
  });
  const editor = {
    ...original,
    revision: 2,
    data: {
      ...original.data,
      fonts: [{ id: "font", title: "Fixture font", asset: ref(font) }],
      overlays: [
        {
          id: "overlay",
          start: 1,
          end: 3,
          text: "你好 OpenDirector",
          x: 0.1,
          y: 0.8,
          maxWidth: 0.8,
          fontId: "font",
          style: {
            fontSize: 18,
            color: "#FFFFFF",
            align: "center",
            lineHeight: 1.2,
            background: null,
            stroke: null,
          },
          sourceAsset: ref(source),
        },
      ],
    },
  } as TimelineDocument;
  const snapshot: ProjectSnapshot = {
    ...base,
    editorDocuments: base.editorDocuments.map((doc) =>
      doc.id === editor.id ? editor : doc,
    ),
  };
  return { snapshot, editor };
}

async function harness() {
  const { snapshot: initial, editor } = timelineFixture();
  let snapshot = initial;
  const client = new CreationClient(snapshot.project.id);
  client.install(snapshot);
  client.mediaUrl = async (id) => `blob:${id}`;
  client.textContent = async () => "fixture text";
  client.assetForSource = (src) =>
    snapshot.assets.find(
      (asset) =>
        `blob:${asset.id}` === src ||
        assetSource(client.id, asset.id) === src,
    );
  client.view = async () => ({
    projectId: client.id,
    clientId: "fixture",
    viewport: { x: 0, y: 0, zoom: 1 },
    selectedItemIds: [],
    activeEditorId: null,
    playheads: [],
    generationCounts: {},
  });
  const projection = new CreationProjection(client);
  const document = await projection.read();
  projection.baseline = document;
  projection.basis = snapshot;
  const writes: {
    type: string;
    expectedVersions: readonly ObjectVersion[];
    operations: readonly CreationOperation[];
  }[] = [];

  const findObject = (current: ProjectSnapshot, version: ObjectVersion) => {
    switch (version.objectType) {
      case "editor_document":
        return current.editorDocuments.find((doc) => doc.id === version.id);
      case "canvas_item":
        return current.canvasItems.find((item) => item.id === version.id);
      case "asset":
        return current.assets.find((asset) => asset.id === version.id);
      case "project":
        return current.project.id === version.id ? current.project : undefined;
      default:
        return undefined;
    }
  };

  client.command = (async (
    type: string,
    payload: unknown,
    versions: readonly ObjectVersion[] = [],
  ) => {
    const operations =
      type === "creation.batch"
        ? ((payload as { operations: CreationOperation[] }).operations ?? [])
        : [];
    writes.push({ type, expectedVersions: versions, operations });
    for (const version of versions) {
      const current = findObject(snapshot, version);
      if (!current || current.revision !== version.revision) {
        throw new CreationCommandError({
          status: "rejected",
          commandId: crypto.randomUUID(),
          projectId: snapshot.project.id,
          inputFingerprint: "a".repeat(64),
          changed: [],
          jobIds: [],
          eventCursor: null,
          issues: [
            {
              code: "revision_conflict",
              objectId: version.id,
              field: null,
              message: `at revision ${current?.revision}, expected ${version.revision}`,
            },
          ],
        } as CommandReceipt);
      }
    }
    const changed: { objectType: "editor_document"; id: string; revision: number }[] = [];
    let editorDocuments = snapshot.editorDocuments;
    for (const operation of operations) {
      if (operation.type !== "editor.save") {
        throw new Error(`unexpected operation ${operation.type}`);
      }
      const incoming = operation.payload.document;
      const index = editorDocuments.findIndex((doc) => doc.id === incoming.id);
      assert.notEqual(index, -1);
      const previous = editorDocuments[index]!;
      const saved = {
        ...previous,
        ...incoming,
        revision: previous.revision + 1,
        schemaVersion: 1,
      } as EditorDocument;
      editorDocuments = editorDocuments.map((doc) =>
        doc.id === saved.id ? saved : doc,
      );
      changed.push({
        objectType: "editor_document",
        id: saved.id,
        revision: saved.revision,
      });
    }
    snapshot = {
      ...snapshot,
      editorDocuments,
      eventCursor: snapshot.eventCursor + 1,
    };
    client.install(snapshot);
    return {
      status: "applied",
      commandId: crypto.randomUUID(),
      projectId: snapshot.project.id,
      inputFingerprint: "b".repeat(64),
      changed,
      jobIds: [],
      issues: [],
      eventCursor: snapshot.eventCursor,
    } as CommandReceipt;
  }) as typeof client.command;

  const externalEdit = (text: string) => {
    const current = snapshot.editorDocuments.find(
      (doc): doc is TimelineDocument => doc.id === editor.id,
    )!;
    const target = {
      ...current,
      revision: current.revision + 1,
      data: {
        ...current.data,
        overlays: current.data.overlays!.map((overlay) =>
          overlay.id === "overlay" ? { ...overlay, text } : overlay,
        ),
      },
    } as TimelineDocument;
    snapshot = {
      ...snapshot,
      editorDocuments: snapshot.editorDocuments.map((doc) =>
        doc.id === target.id ? target : doc,
      ),
      eventCursor: snapshot.eventCursor + 1,
    };
    client.install(snapshot);
  };

  return {
    client,
    projection,
    document,
    editor,
    writes,
    currentSnapshot: () => snapshot,
    externalEdit,
  };
}

function workspaceSaveQueue(
  client: CreationClient,
  projection: CreationProjection,
  historyCurrent: { present: CanvasDocument },
  readEpoch: () => number,
) {
  const queue = new SaveQueue<PendingSave>(async ({ snapshot, saveView }) => {
    try {
      if (
        !projection.baseline ||
        !sameCanvasContent(snapshot, projection.baseline)
      )
        await projection.save(snapshot, { saveView: false });
      if (saveView) await projection.saveView(snapshot);
      return true;
    } catch {
      return false;
    }
  });
  const state = {
    epoch: readEpoch,
    current: () => historyCurrent.present,
  };
  const persist = (
    snapshot: CanvasDocument,
    saveView = true,
    automatic = false,
  ) =>
    enqueueWorkspaceSave(
      queue,
      snapshot,
      saveView,
      automatic,
      state.epoch(),
      state,
    );
  return { queue, persist };
}

test("Workspace autosave — clean external edit then UI continuation saves once from the refreshed revision", async () => {
  const {
    client,
    projection,
    document,
    editor,
    writes,
    currentSnapshot,
    externalEdit,
  } = await harness();
  let epoch = 0;
  const historyCurrent = { present: document };
  const { queue, persist } = workspaceSaveQueue(
    client,
    projection,
    historyCurrent,
    () => epoch,
  );

  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  assert.equal(queue.runWhenIdle(async () => gate), true);
  const staleAuto = persist(document, true, true);

  externalEdit("Agent 修改");
  assert.equal(
    currentSnapshot().editorDocuments.find((doc) => doc.id === editor.id)!
      .revision,
    3,
  );
  const refreshed = await projection.read(client.snapshot);
  const merged = {
    ...refreshed,
    viewport: historyCurrent.present.viewport,
    settings: historyCurrent.present.settings,
  };
  installRefreshedProjection(projection, client.snapshot, merged, () => {
    epoch += 1;
  });

  const timelineNode = merged.nodes.find((node) => node.type === "timeline")!;
  const session = new CreationEditorSession(client, merged, timelineNode.id);
  assert.equal(
    session.projection.basis.editorDocuments.find((doc) => doc.id === editor.id)!
      .revision,
    3,
  );
  writes.length = 0;

  release();
  assert.equal(await staleAuto, true);
  historyCurrent.present = merged;

  epoch += 1;
  await queue.wait();
  assert.equal(await persist(historyCurrent.present), true);
  const draft = structuredClone(timelineNode.data.timeline!);
  draft.overlays![0]!.text = "UI 接续";
  await session.apply({ timeline: draft });

  assert.equal(writes.length, 1, "continuation saves exactly once");
  assert.equal(
    writes[0]!.expectedVersions.find((v) => v.objectType === "editor_document")!
      .revision,
    3,
  );
  const saved = currentSnapshot().editorDocuments.find(
    (doc): doc is TimelineDocument => doc.id === editor.id,
  )!;
  assert.equal(saved.revision, 4);
  assert.equal(saved.data.overlays![0]!.id, "overlay");
  assert.equal(saved.data.overlays![0]!.text, "UI 接续");
});

test("Workspace autosave — genuinely divergent dirty editor drafts still reject with a stale basis", async () => {
  const { client, document, editor, writes, currentSnapshot, externalEdit } =
    await harness();
  const timelineNode = document.nodes.find((node) => node.type === "timeline")!;
  const session = new CreationEditorSession(client, document, timelineNode.id);
  const dirty = structuredClone(timelineNode.data.timeline!);
  dirty.overlays![0]!.text = "Uncommitted draft";

  externalEdit("Remote version");
  writes.length = 0;
  await assert.rejects(
    session.apply({ timeline: dirty }),
    (error: unknown) =>
      error instanceof CreationCommandError &&
      error.receipt.issues.some((issue) => issue.code === "revision_conflict"),
  );
  assert.equal(writes.length, 1, "dirty draft is not retried with newer versions");
  assert.equal(
    writes[0]!.expectedVersions.find((v) => v.objectType === "editor_document")!
      .revision,
    2,
  );
  assert.equal(
    session.projection.basis.editorDocuments.find((doc) => doc.id === editor.id)!
      .revision,
    2,
  );
  const saved = currentSnapshot().editorDocuments.find(
    (doc): doc is TimelineDocument => doc.id === editor.id,
  )!;
  assert.equal(saved.revision, 3);
  assert.equal(saved.data.overlays![0]!.text, "Remote version");
});

test("Workspace autosave — scheduled timers require both the same epoch and current document", async () => {
  const { document } = await harness();
  let epoch = 0;
  const state = {
    epoch: () => epoch,
    current: () => document,
  };
  assert.equal(canRunScheduledAutosave(0, document, state, false), true);
  epoch += 1;
  assert.equal(canRunScheduledAutosave(0, document, state, false), false);
  assert.equal(canRunScheduledAutosave(1, document, state, false), true);
  assert.equal(canRunScheduledAutosave(1, document, state, true), false);
  const other = { ...document, viewport: { ...document.viewport, zoom: 2 } };
  assert.equal(
    canRunScheduledAutosave(1, other, state, false),
    false,
  );
});

test("Save Queue — coalesced automatic entries persist the latest current snapshot", async () => {
  const seen: string[] = [];
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let current = "first";
  const queue = new SaveQueue<string>(async (value) => {
    seen.push(value);
    return true;
  });
  assert.equal(queue.runWhenIdle(async () => gate), true);
  const first = queue.enqueue("first", "project-a", {
    automatic: true,
    isCurrent: () => current === "first",
  });
  current = "latest";
  const latest = queue.enqueue("latest", "project-a", {
    automatic: true,
    isCurrent: () => current === "latest",
  });
  assert.equal(first, latest);
  release();
  assert.equal(await latest, true);
  assert.deepEqual(seen, ["latest"]);
});

test("Save Queue — stale automatic entries are dropped while explicit entries remain barriers", async () => {
  const seen: string[] = [];
  let release!: () => void;
  const gate = new Promise<void>((resolve) => {
    release = resolve;
  });
  let current = "old";
  const queue = new SaveQueue<string>(async (value) => {
    seen.push(value);
    return true;
  });
  assert.equal(queue.runWhenIdle(async () => gate), true);
  const stale = queue.enqueue("old", "project-a", {
    automatic: true,
    isCurrent: () => current === "old",
  });
  current = "refreshed";
  const explicit = queue.enqueue("explicit");
  release();
  assert.equal(await stale, true);
  assert.equal(await explicit, true);
  assert.deepEqual(seen, ["explicit"]);
});
