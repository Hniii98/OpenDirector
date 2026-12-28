import type { ProjectSnapshot } from "../../../contracts/generated.ts";
import type { ReferenceContent } from "../../assistant/chatReferenceContent.ts";
import type { CanvasNode } from "../../providers/model.ts";
import { currentAsset, itemSpec } from "../../../backend/creationClient.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

export type FirstEdit = (
  ids: readonly string[],
  apply: (workspace: WorkspaceRuntime) => void,
  settled?: () => void,
  validate?: (basis: ProjectSnapshot, snapshot: ProjectSnapshot) => boolean,
) => boolean;

export function promptSourcesMatch(
  basis: ProjectSnapshot, snapshot: ProjectSnapshot,
  content: ReferenceContent, prepared: readonly CanvasNode[],
) {
  const sources = new Set<string>();
  const assets = new Set<string>();
  for (const part of content) {
    if (part.type !== "reference") continue;
    if (part.binding === "asset") assets.add(part.assetId);
    else if (part.nodeId) {
      const added = prepared.find(node => node.id === part.nodeId);
      if (!added) sources.add(part.nodeId);
      else {
        if (!added.data.backendAssetId || basis.canvasItems.some(item => item.id === added.id) ||
            snapshot.canvasItems.some(item => item.id === added.id)) return false;
        assets.add(added.data.backendAssetId);
      }
    } else return false;
  }
  if (!sources.size && !assets.size) return true;
  const expected = editVersions(basis, [], sources, assets);
  return expected !== undefined && expected === editVersions(snapshot, [], sources, assets);
}

export function editVersions(
  snapshot: ProjectSnapshot, ids: readonly string[],
  following: ReadonlySet<string> = new Set(), assets: ReadonlySet<string> = new Set(),
) {
  if (!ids.length && !following.size && !assets.size) return String(snapshot.eventCursor);
  const sources = new Set(following);
  const items = new Map(snapshot.canvasItems.map(item => [item.id, item]));
  const targets = new Set(ids);
  const editors = new Set<string>();
  const versions = new Map<string, number>();
  for (const id of targets) {
    const item = items.get(id);
    if (!item?.visible || item.locked) return;
    versions.set("item:" + id, item.revision);
    if (item.parentId) targets.add(item.parentId);
    if (item.binding.role === "editor") editors.add(item.binding.objectRef.id);
    if ("editors" in item) item.editors.forEach(editor => editors.add(editor.id));
    const spec = itemSpec(snapshot, item);
    if (!spec) continue;
    versions.set("spec:" + spec.id, spec.revision);
    for (const ref of snapshot.references) {
      if (ref.targetSpecId !== spec.id || !ref.active) continue;
      versions.set("reference:" + ref.id, ref.revision);
      if (ref.binding === "follow_current") sources.add(ref.source.id);
    }
  }
  for (const id of sources) {
    const source = items.get(id);
    if (!source) return;
    if (source.parentId) sources.add(source.parentId);
    versions.set("source:" + id, source.revision);
    if (source.binding.role === "editor") editors.add(source.binding.objectRef.id);
    if ("editors" in source) source.editors.forEach(editor => editors.add(editor.id));
    const upstream = itemSpec(snapshot, source);
    if (upstream) versions.set("sourceSpec:" + upstream.id, upstream.revision);
    const asset = currentAsset(snapshot, source);
    if (asset) versions.set("sourceAsset:" + id + ":" + asset.id + ":" + asset.fingerprint, asset.revision);
  }
  for (const id of assets) {
    const asset = snapshot.assets.find(item => item.id === id);
    if (!asset) return;
    versions.set("asset:" + id + ":" + asset.fingerprint, asset.revision);
  }
  for (const editor of snapshot.editorDocuments) {
    if (editors.has(editor.id)) versions.set("editor:" + editor.id, editor.revision);
  }
  return JSON.stringify([...versions].sort());
}
