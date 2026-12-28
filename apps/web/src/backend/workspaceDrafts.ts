import { clientPartitionId } from "./api.ts";
import { clearReloadMarker, markDraftStale, staleOnReload } from "./draftStorage.ts";
import { ancestors } from "../features/canvas/hierarchy.ts";
import { canvasDraftNodeBase, rebaseCanvasDocument, type NodeRebaseConflict } from "./canvasRebase.ts";
import { sameCanvasContent, sameCanvasEdge, sameCanvasNode } from "../features/canvas/history.ts";
import type { CanvasDocument, CanvasEdge, CanvasNode } from "../features/providers/model.ts";

type Change<T> = { before?: T; after?: T; submitted?: T | null };
type CanvasDraft = {
  projectId: string;
  clientId: string;
  nodes: Change<CanvasNode>[];
  layout: (Placement | CanvasNode)[];
  hidden: Change<CanvasNode>[];
  edges: Change<CanvasEdge>[];
  stale?: boolean;
};

const canvasDraftKey = (projectId: string) => `opendirector.canvasDraft.v2:${clientPartitionId}:${projectId}`;
const staleDrafts = new Set<string>();

function clearStaleDraft(key: string) {
  staleDrafts.delete(key);
  clearReloadMarker(key);
}

function changeId<T extends { id: string }>(change: Change<T>) {
  return (change.before ?? change.after ?? change.submitted)!.id;
}

type Placement = Pick<CanvasNode, "id" | "position" | "parentId" | "width" | "height" | "autoLayout">;

function affectedLayout(baseline: CanvasNode[], edits: Change<CanvasNode>[]) {
  const layout: (Placement | CanvasNode)[] = [];
  if (!edits.some(({ before, after, submitted }) =>
    [before, after, submitted].some(node => node?.parentId || node?.type === "group"))) return layout;
  const changed = new Set(edits.map(changeId));
  const byId = new Map(baseline.map(node => [node.id, node]));
  const parents = new Set<string>();
  for (const { before, after, submitted } of edits) {
    for (const item of [before, after, submitted]) {
      let id = item?.parentId;
      while (id && !parents.has(id)) {
        parents.add(id);
        id = byId.get(id)?.parentId;
      }
    }
  }
  for (const node of baseline) {
    const { id, parentId, position, width, height, autoLayout } = node;
    if (changed.has(id)) continue;
    if (parents.has(id)) layout.push(node);
    else if (parentId && ancestors(node, byId).some(parent => changed.has(parent.id)))
      layout.push({ id, parentId, position, width, height, autoLayout });
  }
  return layout;
}

function restoreLayout(draft: CanvasDraft, server: CanvasDocument) {
  if (!draft.layout?.length) return;
  const current = new Map(server.nodes.map(node => [node.id, node]));
  for (const saved of draft.layout) {
    const node = current.get(saved.id);
    const { position, parentId, width, height, autoLayout } = saved;
    const original = node
      ? { ...node, position, parentId, width, height, autoLayout }
      : "data" in saved ? saved : undefined;
    if (original) draft.nodes.push({ before: original, after: original });
  }
}

function incidentEdges(nodes: Change<CanvasNode>[]) {
  const ids = new Set(nodes.map(changeId));
  return (edge: CanvasEdge) => ids.has(edge.source) || ids.has(edge.target);
}

function changes<T extends { id: string }>(
  base: T[], edited: T[], equal: (a: T, b: T) => boolean, submitted?: T[], include?: (item: T) => boolean,
) {
  if (base === edited && !submitted && !include) return [];
  const previous = new Map(base.map(item => [item.id, item]));
  const pending = submitted && new Map(submitted.map(item => [item.id, item]));
  const result: Change<T>[] = [];
  const record = (id: string, after?: T) => {
    const before = previous.get(id), sent = pending?.get(id);
    const differs = (item?: T) => sent !== item && (!sent || !item || !equal(sent, item));
    const intermediate = pending && differs(before) && differs(after);
    if (intermediate || !before || !after || include?.(before) || !equal(before, after))
      result.push({ before, after, submitted: intermediate ? sent ?? null : undefined });
    previous.delete(id);
    pending?.delete(id);
  };
  for (const after of edited) record(after.id, after);
  for (const id of previous.keys()) record(id);
  if (pending) for (const id of pending.keys()) record(id);
  return result;
}

function resolveSubmitted<T extends { id: string }>(
  changes: Change<T>[], server: T[],
  select: (before?: T, after?: T, submitted?: T, remote?: T) => T | undefined,
) {
  if (!changes.some(change => change.submitted !== undefined)) return;
  const remote = new Map(server.map(item => [item.id, item]));
  for (const change of changes) {
    if (change.submitted !== undefined)
      change.before = select(change.before, change.after, change.submitted ?? undefined, remote.get(changeId(change)));
  }
}

function apply<T extends { id: string }>(current: T[], edits: Change<T>[], side: "before" | "after") {
  if (!edits.length) return current;
  const result = new Map(current.map(item => [item.id, item]));
  for (const change of edits) {
    const value = change[side];
    if (value) result.set(value.id, value);
    else result.delete(changeId(change));
  }
  return [...result.values()];
}

export function writeCanvasDraft(
  projectId: string, document: CanvasDocument, baseline?: CanvasDocument, submitted?: CanvasDocument,
): boolean {
  if (!baseline || document.id !== projectId || baseline.id !== projectId) return false;
  try {
    const pending = submitted?.id === projectId && submitted !== document ? submitted : undefined;
    const edges = changes(baseline.edges, document.edges, sameCanvasEdge, pending?.edges);
    const endpoints = new Set<string>();
    for (const change of edges) {
      for (const edge of [change.before, change.after, change.submitted]) {
        if (!edge) continue;
        endpoints.add(edge.source);
        endpoints.add(edge.target);
      }
    }
    const nodes = changes(baseline.nodes, document.nodes, sameCanvasNode, pending?.nodes,
      endpoints.size ? node => endpoints.has(node.id) : undefined);
    const draft: CanvasDraft = {
      projectId,
      clientId: clientPartitionId,
      nodes,
      layout: affectedLayout(baseline.nodes, nodes),
      hidden: changes(baseline.hiddenNodes ?? [], document.hiddenNodes ?? [], sameCanvasNode, pending && (pending.hiddenNodes ?? [])),
      edges: nodes.length ? changes(baseline.edges, document.edges, sameCanvasEdge, pending?.edges, incidentEdges(nodes)) : edges,
      stale: false,
    };
    const key = canvasDraftKey(projectId);
    if (!draft.nodes.length && !draft.hidden.length && !draft.edges.length) {
      sessionStorage.removeItem(key);
      clearStaleDraft(key);
      return true;
    }
    sessionStorage.setItem(key, JSON.stringify(draft));
    clearStaleDraft(key);
    return true;
  } catch {
    const key = canvasDraftKey(projectId);
    staleDrafts.add(key);
    markDraftStale("sessionStorage", key);
    return false;
  }
}

function recoverDraft(base: CanvasDocument, local: CanvasDocument, remote: CanvasDocument) {
  try {
    return rebaseCanvasDocument(base, local, remote);
  } catch {
    const mine = new Map(local.nodes.map(node => [node.id, node]));
    const theirs = new Map(remote.nodes.map(node => [node.id, node]));
    const links = new Map<string, Set<string>>();
    for (const { before, after } of changes(remote.edges, local.edges, sameCanvasEdge)) {
      const edge = (after ?? before)!;
      if (!links.has(edge.target)) links.set(edge.target, new Set());
      links.get(edge.target)!.add(edge.id);
    }
    const conflicts: NodeRebaseConflict[] = [];
    for (const id of new Set([...mine.keys(), ...theirs.keys()])) {
      const left = mine.get(id), right = theirs.get(id);
      if (left && right && sameCanvasNode(left, right) && !links.has(id)) continue;
      conflicts.push({
        nodeId: id, label: (left ?? right)!.data.title,
        groups: left?.parentId !== right?.parentId ? ["geometry_hierarchy"] : [],
        localNode: left, remoteNode: right, edgeIds: links.get(id),
      });
    }
    return { merged: remote, local, remote, conflicts };
  }
}

export function hasCanvasDraft(projectId: string) {
  try {
    return sessionStorage.getItem(canvasDraftKey(projectId)) !== null;
  } catch {
    return false;
  }
}

export function readCanvasDraft(server: CanvasDocument) {
  try {
    const key = canvasDraftKey(server.id);
    const raw = sessionStorage.getItem(key);
    if (!raw) return;
    const draft = JSON.parse(raw) as CanvasDraft;
    if (draft.projectId !== server.id || draft.clientId !== clientPartitionId ||
        !Array.isArray(draft.nodes) || !Array.isArray(draft.hidden) || !Array.isArray(draft.edges)) return;
    resolveSubmitted(draft.nodes, server.nodes, (before, after, submitted, remote) =>
      canvasDraftNodeBase(before, after, submitted, remote, server.id));
    resolveSubmitted(draft.hidden, server.hiddenNodes ?? [], canvasDraftNodeBase);
    resolveSubmitted(draft.edges, server.edges, (before, after, submitted, remote) =>
      sameCanvasEdge(before, after) || sameCanvasEdge(submitted, remote) ? submitted : before);
    const incident = incidentEdges(draft.nodes);
    const unaffectedEdges = server.edges.filter(edge => !incident(edge));
    restoreLayout(draft, server);
    const reconstruct = (side: "before" | "after") => ({
      ...server,
      nodes: apply(server.nodes, draft.nodes, side),
      hiddenNodes: apply(server.hiddenNodes ?? [], draft.hidden, side),
      edges: apply(unaffectedEdges, draft.edges, side),
    });
    const local = reconstruct("after");
    const hidden = new Map(server.hiddenNodes?.map(node => [node.id, node]));
    for (const { before, after } of draft.hidden) {
      if (!before && after && !hidden.has(after.id)) hidden.set(after.id, after);
    }
    const remote = hidden.size ? { ...server, hiddenNodes: [...hidden.values()] } : server;
    const result = recoverDraft(reconstruct("before"), local, remote);
    result.remote = server;
    if (!result.conflicts.length && sameCanvasContent(result.merged, server)) {
      clearCanvasDraft(server.id);
      return;
    }
    return { ...result, stale: draft.stale === true || staleDrafts.has(key) || staleOnReload(key) };
  } catch {
    return;
  }
}

export function clearCanvasDraft(projectId: string) {
  const key = canvasDraftKey(projectId);
  try {
    sessionStorage.removeItem(key);
    clearStaleDraft(key);
    return true;
  } catch {
    return false;
  }
}
