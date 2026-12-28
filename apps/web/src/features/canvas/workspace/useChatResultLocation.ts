import { useEffect, useRef, useState } from "react";
import { getEditingState } from "../../../backend/editSession.ts";
import type { Asset, CommandReceipt } from "../../../contracts/generated.ts";
import type { ChatAsset } from "../../../backend/chat.ts";
import { ApiError, request, storageRequest } from "../../../backend/api.ts";
import { CreationCommandError, creationClient, creationPath, currentAsset, objectVersion, visibleItems } from "../../../backend/creationClient.ts";
import { findAssetItem, showExistingItem, showNewAssetItem } from "../canvasAssetPlacement.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

type DocumentPlacement = {
  commandId: string;
  id: string;
  position: { x: number; y: number };
  title: string;
  revision: number;
  text: string;
};

export function useChatResultLocation(rt: WorkspaceRuntime, requestCanvasEntry: () => boolean | Promise<boolean>) {
  const [destination, setDestination] = useState<{ projectId: string; itemId: string; assetId?: string; created?: boolean } | null>(null);
  const queue = useRef(Promise.resolve());
  const { doc, canvasVisible, workspaceMode } = rt;

  // The ordinary mode switch preserves the viewport. Apply explicit focus only
  // after the canvas and the acknowledged display item have both been rendered.
  useEffect(() => {
    if (!destination) return;
    if (doc.id !== destination.projectId || !canvasVisible) {
      setDestination(null);
      return;
    }
    const snapshot = creationClient(doc.id).snapshot;
    const item = snapshot.canvasItems.find(candidate => candidate.id === destination.itemId);
    if (!item || !visibleItems(snapshot).has(item.id) ||
      (destination.assetId && currentAsset(snapshot, item)?.id !== destination.assetId)) {
      rt.notify(rt.t(destination.assetId ? "canvasNodes.assets.versionChanged" : "assistant.reply.unavailable"));
      setDestination(null);
      return;
    }
    const node = doc.nodes.find(candidate => candidate.id === item.id);
    if (!node) {
      if (!destination.assetId && !destination.created) setDestination(null);
      return;
    }
    if (destination.assetId || destination.created) rt.selectAndFocus(node);
    else if (rt.selected.length === 1 && rt.selected[0] === item.id) rt.selectionPresentation.fitSelection();
    else {
      setDestination(null);
      return;
    }
    rt.root.current?.focus({ preventScroll: true });
    setDestination(null);
  }, [rt, destination, doc, canvasVisible]);

  const locate = async (asset: Asset, preferredId?: string | null) => {
    const active = () => rt.mounted.current && !rt.switchPending.current &&
      rt.doc.id === asset.projectId && rt.workspaceMode === workspaceMode;
    if (!active() || !await requestCanvasEntry() || !active()) return;
    const client = creationClient(asset.projectId);
    await rt.saveQueue.current?.wait();
    if (!active()) return;
    const snapshot = await client.refresh();
    if (!active()) return;
    const saved = snapshot.assets.find(candidate => candidate.id === asset.id);
    if (!saved) throw new Error(rt.t("canvas.workspace.error.assetMissing"));
    if (saved.revision !== asset.revision || saved.fingerprint !== asset.fingerprint)
      throw new Error(rt.t("canvasNodes.assets.versionChanged"));

    const item = findAssetItem(snapshot, saved.id, preferredId);
    // A handoff or a remote hide may have occurred while refreshing the snapshot.
    if (getEditingState(asset.projectId)?.mode === "preview" && (!item || !visibleItems(snapshot).has(item.id)))
      throw new Error(rt.t("canvas.workspace.preview.mode"));
    // Showing an unadopted candidate creates a material binding to this version.
    const itemId = item ? await showExistingItem(client, item)
      : await showNewAssetItem(client, saved, rt.center());
    if (!active()) return;
    showOnCanvas(itemId, saved.id);
  };

  const showOnCanvas = (itemId: string, assetId?: string, documentPlacement = false) => {
    rt.setPanel(null);
    rt.changeWorkspaceMode("canvas", { preserveModelSetup: documentPlacement });
    if (rt.assistantLayout.mobile) rt.setAssistantOpen(false);
    setDestination({ projectId: doc.id, itemId, assetId, created: documentPlacement });
  };

  const locateCanvasItem = async (itemId: string) => {
    if (workspaceMode !== "canvas" && !await requestCanvasEntry()) return;
    if (!rt.mounted.current || rt.switchPending.current || rt.doc.id !== doc.id || rt.workspaceMode !== workspaceMode) return;
    const node = rt.doc.nodes.find(candidate => candidate.id === itemId);
    if (!node || (node.type !== "text" && node.type !== "group")) {
      rt.notify(rt.t("assistant.reply.unavailable"));
      return;
    }
    rt.setSelected([itemId]);
    rt.setDismissedComposer(null);
    showOnCanvas(itemId);
  };

  const viewChatResult = (asset: Asset, preferredId?: string | null) => {
    const next = queue.current.then(() => locate(asset, preferredId));
    queue.current = next.catch(() => {});
    return next;
  };
  const placeDocument = async (source: ChatAsset) => {
    const active = () => rt.mounted.current && !rt.switchPending.current && rt.doc.id === doc.id &&
      rt.workspaceMode === workspaceMode && getEditingState(doc.id)?.mode !== "preview";
    if (!active()) return;
    const client = creationClient(doc.id);
    await rt.saveQueue.current?.wait();
    if (!active()) return;
    const snapshot = await client.refresh();
    const asset = snapshot.assets.find(item => item.id === source.id);
    if (!asset || asset.fingerprint !== source.fingerprint)
      throw new Error(rt.t("canvasNodes.assets.versionChanged"));
    if (!active()) return;
    const key = ["opendirector.document", doc.id, asset.id, asset.fingerprint].join(":");
    let placement: DocumentPlacement | null;
    try {
      placement = JSON.parse(sessionStorage.getItem(key) ?? "null");
    } catch {
      throw new Error(rt.t("assistant.panel.placementStorage"));
    }
    if (placement) {
      const receipt = await storageRequest<CommandReceipt>(
        creationPath(doc.id) + "/receipts/" + placement.commandId,
      ).catch(error => {
        if (error instanceof ApiError && error.code === "missing_receipt") return null;
        throw error;
      });
      if (receipt) {
        if (receipt.status !== "rejected") await client.refresh(receipt.eventCursor ?? undefined);
        sessionStorage.removeItem(key);
        if (receipt.status === "rejected") throw new CreationCommandError(receipt);
        if (active()) showOnCanvas(placement.id, undefined, true);
        return;
      }
      if (typeof placement.text !== "string" || typeof placement.title !== "string" || !Number.isInteger(placement.revision))
        throw new Error(rt.t("assistant.panel.placementStorage"));
    } else {
      const text = await request<string>(creationPath(doc.id) + "/assets/" + asset.id + "/text?canvas=true");
      if (!active()) return;
      const center = rt.center();
      const x = client.snapshot.canvasItems.reduce((right, item) =>
        item.visible && !item.parentId ? Math.max(right, item.position.x + item.width + 48) : right, center.x - 380);
      placement = {
        commandId: crypto.randomUUID(), id: crypto.randomUUID(), position: { x, y: center.y - 270 },
        title: asset.name, revision: asset.revision, text,
      };
      try {
        sessionStorage.setItem(key, JSON.stringify(placement));
      } catch {
        throw new Error(rt.t("assistant.panel.placementStorage"));
      }
    }
    if (!active()) return;
    const { commandId, id, position, title, revision, text } = placement;
    try {
      await client.command("canvas.show", { item: {
        id, position, projectId: doc.id, kind: "text", title, width: 760, height: 540,
        binding: { role: "empty", manualText: text },
      } }, [objectVersion("asset", { id: asset.id, revision })], undefined, commandId);
    } catch (error) {
      if (error instanceof CreationCommandError) sessionStorage.removeItem(key);
      throw error;
    }
    sessionStorage.removeItem(key);
    if (active()) showOnCanvas(id, undefined, true);
  };
  return { viewChatResult, locateCanvasItem, placeDocument };
}
