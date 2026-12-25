import { lazy, Suspense, useEffect } from "react";

import type { AssistantModelSelection } from "../../../backend/chat.ts";
import { assetSource } from "../../../backend/assetSource.ts";
import { creationClient } from "../../../backend/creationClient.ts";
import { CreationEditorSession } from "../../../backend/creationEditorSession";
import { projectAssetMetadata } from "../../../backend/creationProjection.ts";
import { MediaPublication } from "../../../backend/mediaPublication";
import {
  TimelinePackageImport,
  exportTimelinePackage as exportNativeTimelinePackage,
} from "../../../backend/timelinePackages";
import { timelinePublication } from "../../../backend/timelinePublication";
import { workspaceProjection } from "../../../backend/workspace";
import { EditorModal } from "../../media-tools/EditorModal";
import { LocalImageTools } from "../../media-tools/LocalImageTools";
import {
  CANVAS_TOOLS,
  createCanvasToolTask,
  initialToolParameters,
} from "../../media-tools/toolCatalog";
import { ToolEditor } from "../../media-tools/ToolEditor";
import { MotionEditor } from "../../motion/MotionEditor";
import { TimelineEditor } from "../../timeline/TimelineEditor";
import { readLocalResource } from "../../timeline/timelineExport.ts";
import { CharacterWorkshopEditor } from "../CharacterWorkshopEditor";
import { captureEditorSource, validateNodeActionSource } from "../linkedResults";
import type { EditorGuardHandle } from "./editorGuard.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";
import { EditorModeSwitchContext } from "./WorkspaceModeSwitch";
import { DirectorStage } from "./workspaceChrome.tsx";

const ImageEditor = lazy(() =>
  import("../../media-tools/ImageEditor").then((m) => ({
    default: m.ImageEditor,
  })),
);
const LocalMediaEditor = lazy(() =>
  import("../../media-tools/LocalMediaEditor").then((m) => ({
    default: m.LocalMediaEditor,
  })),
);
const StackEditor = lazy(() =>
  import("../../media-tools/StackEditor").then((m) => ({
    default: m.StackEditor,
  })),
);

export type { EditorGuardHandle };

export interface EditorHostProps {
  rt: WorkspaceRuntime;
  readOnly: boolean;
  getAssistantModel: () => AssistantModelSelection | null;
}

export function EditorHost({
  rt,
  readOnly,
  getAssistantModel,
}: EditorHostProps) {
  const {
    addLinkedOutputs,
    assistantModels,
    backendCatalog,
    commitEditorData,
    commitNodeMotion,
    doc,
    editing,
    editorMode,
    editorOrigin,
    editorOutputs,
    editorSaving,
    editorSession,
    focusSelection,
    historyRef,
    invalidateScheduledAutosave,
    liveCanvas,
    maskTool,
    mediaPublications,
    notify,
    persist,
    publishNodeMotionResult,
    registerEditorGuard,
    requestCloseEditor,
    resources,
    saveActionDraft,
    saveQueue,
    selectAndFocus,
    setActionSession,
    setEditing,
    setHistory,
    t,
  } = rt;

  useEffect(() => {
    return () => registerEditorGuard(null);
  }, [editing?.id, editorMode, registerEditorGuard]);

  if (!editing) return null;

  const handleClose = () => {
    void requestCloseEditor();
  };

  if (editorMode === "default" && editing.type === "character_workshop") {
    return (
      <EditorModeSwitchContext.Provider value={null}>
        <CharacterWorkshopEditor
          key={editing.id}
          projectId={doc.id}
          nodeId={editing.id}
          canvasSources={liveCanvas.sources}
          models={backendCatalog.models}
          modelsLoading={backendCatalog.loading}
          preferredModels={assistantModels}
          getAssistantModel={getAssistantModel}
          onClose={handleClose}
        />
      </EditorModeSwitchContext.Provider>
    );
  }

  if (editorMode === "default" && editing.type === "timeline") {
    return (
      <TimelineEditor
        node={editing}
        latestNode={doc.nodes.find((node) => node.id === editing.id)}
        readOnly={readOnly}
        onRefreshFromProject={() => {
          if (readOnly) return;
          const current = historyRef.current.present;
          const node = current.nodes.find((node) => node.id === editing.id);
          if (node) {
            editorSession.current = new CreationEditorSession(
              creationClient(current.id),
              current,
              node.id,
            );
            editorOrigin.current = captureEditorSource(current.id, node);
            setEditing(node);
          }
        }}
        projectResources={creationClient(doc.id).snapshot.assets.map((asset) =>
          projectAssetMetadata(asset),
        )}
        onReadProjectMedia={async (assetId) => assetSource(doc.id, assetId)}
        resources={[
          ...resources,
          ...doc.nodes
            .filter((node) => node.type === "text")
            .map((node) => ({
              id: `node:${node.id}`,
              nodeId: node.id,
              kind: "text" as const,
              title: node.data.title,
              text: node.data.text ?? "",
              assetId: node.data.backendAssetId,
              mimeType: "text/plain",
            })),
        ]}
        onReadTextResource={async (resource) => {
          const client = creationClient(doc.id);
          const asset = client.snapshot.assets.find(
            (asset) => asset.id === resource.assetId && asset.kind === "text",
          );
          if (!asset) throw new Error(t("timeline.text.sourceError"));
          return {
            title: resource.title,
            mimeType: "text/plain",
            src: await client.mediaUrl(asset.id),
            asset: {
              assetId: asset.id,
              revision: asset.revision,
              fingerprint: asset.fingerprint,
              kind: "text",
            },
          };
        }}
        onReadMediaResource={(resource, signal) =>
          ["image/heic", "image/heif"].includes(resource.mimeType ?? "")
            ? creationClient(doc.id).originalMedia(
                resource.src ?? "",
                resource.mimeType,
                signal,
              )
            : readLocalResource(resource, signal)
        }
        onApply={(timeline) => commitEditorData({ timeline })}
        onExportEditablePackage={async (timeline) => {
          await commitEditorData({ timeline });
          const session: CreationEditorSession = editorSession.current!;
          const basis = session.projection.basis;
          const item = basis.canvasItems.find((item) => item.id === editing.id);
          if (!item || item.binding.role !== "editor")
            throw new Error(t("timeline.package.targetMissing"));
          const editorId = item.binding.objectRef.id;
          const document = basis.editorDocuments.find(
            (document) => document.id === editorId,
          );
          if (!document) throw new Error(t("timeline.package.targetMissing"));
          return exportNativeTimelinePackage(
            session.projection.client,
            document.id,
            document.revision,
          );
        }}
        onPreparePackageImport={(file, replace) => {
          const session: CreationEditorSession | null = editorSession.current;
          if (!session) throw new Error(t("timeline.package.targetMissing"));
          const client = session.projection.client;
          const item = session.projection.basis.canvasItems.find(
            (item) => item.id === session.itemId,
          );
          const editorId =
            item?.binding.role === "editor" ? item.binding.objectRef.id : null;
          const document = session.projection.basis.editorDocuments.find(
            (document) => document.id === editorId,
          );
          if (replace && !document)
            throw new Error(t("timeline.package.targetMissing"));
          const operation = new TimelinePackageImport(
            client,
            file,
            replace
              ? { editorId: document!.id, revision: document!.revision }
              : undefined,
          );
          return async () => {
            if (
              historyRef.current.present.id !== client.id ||
              editorSaving.current
            )
              throw new Error(t("canvas.workspace.error.editorUnavailable"));
            invalidateScheduledAutosave();
            editorSaving.current = true;
            try {
              await saveQueue.current!.wait();
              if (!(await persist(historyRef.current.present)))
                throw new Error(
                  t("canvas.workspace.error.editorDraftSaveFailed"),
                );
              await operation.run();
              const projection = workspaceProjection(client.id);
              const next = await projection.read(client.snapshot);
              if (historyRef.current.present.id !== client.id)
                throw new Error(t("canvas.workspace.error.editorUnavailable"));
              const current = historyRef.current.present;
              const merged = {
                ...next,
                viewport: current.viewport,
                settings: current.settings,
              };
              projection.baseline = merged;
              projection.basis = client.snapshot;
              setHistory((history) => ({ ...history, present: merged }));
              if (replace) {
                const node = merged.nodes.find(
                  (node) => node.id === session.itemId,
                );
                if (!node?.data.timeline)
                  throw new Error(t("timeline.package.targetMissing"));
                editorSession.current = new CreationEditorSession(
                  client,
                  merged,
                  node.id,
                );
                editorOrigin.current = captureEditorSource(client.id, node);
                setEditing(node);
                return node.data.timeline;
              }
            } finally {
              editorSaving.current = false;
              client.install(client.snapshot);
            }
          };
        }}
        onPrepareRender={async (timeline) => {
          if ((await commitEditorData({ timeline })) === false)
            throw new Error(t("canvas.workspace.error.timelineUnsaved"));
          const client = creationClient(doc.id);
          const publish = timelinePublication(
            client,
            editorSession.current!.projection.basis,
            editing.id,
          );
          return Object.assign(async (result: Parameters<typeof publish>[0]) => {
            await publish(result);
            client.install(client.snapshot);
            notify(t("canvas.workspace.toast.compositeSaved"));
            return true;
          }, { inputs: publish.inputs });
        }}
        onRender={(result) => editorOutputs([result])}
        onClose={handleClose}
      />
    );
  }

  if (editorMode === "default" && editing.type === "stack") {
    return (
      <Suspense fallback={null}>
        <StackEditor
          node={editing}
          nodes={doc.nodes}
          onApply={(stack) => commitEditorData({ stack })}
          onClose={handleClose}
          onSelectNode={(id) => {
            const node = doc.nodes.find((node) => node.id === id);
            if (node) selectAndFocus(node);
          }}
        />
      </Suspense>
    );
  }

  if (editorMode === "default" && editing.type === "tool") {
    return (
      <ToolEditor
        node={editing}
        onApply={(tool) => commitEditorData({ tool })}
        onClose={handleClose}
      />
    );
  }

  if (editorMode === "default" && editing.type === "motion") {
    const motionProjectId = doc.id;
    const motionNodeId = editing.id;
    return (
      <MotionEditor
        key={`${motionProjectId}:${motionNodeId}`}
        node={editing}
        projectId={motionProjectId}
        liveTextOverrides={Object.fromEntries(
          doc.edges
            .filter(
              (edge) =>
                edge.target === editing.id &&
                edge.intent === "assembly_input" &&
                edge.assemblySlotId,
            )
            .map((edge) => {
              const srcNode = doc.nodes.find((n) => n.id === edge.source);
              return srcNode?.type === "text" && srcNode.data.text !== undefined
                ? [
                    edge.assemblySlotId!,
                    { title: srcNode.data.title, content: srcNode.data.text },
                  ]
                : null;
            })
            .filter(
              (entry): entry is [string, { title: string; content: string }] =>
                entry !== null,
            ),
        )}
        onApply={(motion, opts) =>
          commitNodeMotion(motionProjectId, motionNodeId, motion, opts)
        }
        onPrepareRender={async (motion) => {
          if (
            (await commitNodeMotion(motionProjectId, motionNodeId, motion, {
              silent: true,
            })) === false
          )
            throw new Error(t("motion.editor.saveFailed"));
          return async (result) =>
            publishNodeMotionResult(
              {
                documentId: motionProjectId,
                nodeId: motionNodeId,
                kind: "motion",
              },
              result,
            );
        }}
        onClose={handleClose}
      />
    );
  }

  if (editorMode === "default" && editing.type === "external") {
    return (
      <Suspense
        fallback={
          <EditorModal
            title={t("canvas.workspace.director.opening")}
            subtitle={t("canvas.workspace.director.subtitle")}
            onClose={handleClose}
          >
            <p>{t("canvas.workspace.director.loading")}</p>
          </EditorModal>
        }
      >
        <DirectorStage
          onPrepareRender={async (localStage) => {
            await commitEditorData({ localStage });
            const origin = editorOrigin.current!;
            const client = creationClient(doc.id);
            mediaPublications.current.set(
              origin,
              new MediaPublication(client, client.snapshot, origin.nodeId),
            );
            return async (result) => addLinkedOutputs(origin, [result]);
          }}
          onRender={(result) => editorOutputs([result])}
          node={editing}
          onApply={(localStage, screenshot) =>
            commitEditorData({
              localStage,
              ...(screenshot
                ? {
                    src: screenshot,
                    mimeType: "image/png",
                    assetState: "ready",
                    media: undefined,
                  }
                : {}),
            })
          }
          onClose={handleClose}
        />
      </Suspense>
    );
  }

  if (editing.type === "image" && ["default", "layers"].includes(editorMode)) {
    return (
      <Suspense fallback={null}>
        <ImageEditor
          node={editing}
          initialTab={editorMode === "layers" ? "layers" : "crop"}
          initialLayers={editing.data.layers}
          embedSourcesOnApply={false}
          onClose={handleClose}
          onApply={(src, layers, crop) =>
            commitEditorData({
              src,
              mimeType: "image/png",
              assetState: "ready",
              layers,
              imageCrop: crop,
              media: crop
                ? { width: crop.width, height: crop.height }
                : layers
                  ? { width: layers.width, height: layers.height }
                  : undefined,
              taskDraft: undefined,
            })
          }
        />
      </Suspense>
    );
  }

  if (
    editing.type === "image" &&
    ["annotation", "grid", "mask"].includes(editorMode)
  ) {
    return (
      <LocalImageTools
        node={editing}
        mode={editorMode as "annotation" | "grid" | "mask"}
        onClose={handleClose}
        onApply={(outputs, task) =>
          editorOutputs(
            outputs.map((output) => ({
              kind: "image",
              src: output.src,
              mimeType: output.mimeType,
              title: output.title,
              media: { width: output.width, height: output.height },
            })),
            task,
          )
        }
        onSelection={(selection) => {
          const origin = editorOrigin.current;
          if (!origin) return;
          const current = validateNodeActionSource(
            historyRef.current.present,
            origin,
          );
          if (!current.node) {
            notify(current.error);
            return;
          }
          const spec = CANVAS_TOOLS.find((tool) => tool.id === maskTool)!;
          const previous =
            current.node.data.taskDraft?.tool === maskTool
              ? current.node.data.taskDraft
              : undefined;
          const draft =
            previous ??
            createCanvasToolTask(
              maskTool,
              [origin.nodeId],
              initialToolParameters(spec),
            );
          saveActionDraft(origin, { ...draft, selection });
          setActionSession({
            ...origin,
            tool: maskTool,
            token: crypto.randomUUID(),
          });
          focusSelection(origin.nodeId);
        }}
      />
    );
  }

  if (
    ["video", "audio"].includes(editing.type) &&
    ["trim", "frame", "extract-audio", "crop"].includes(editorMode)
  ) {
    return (
      <Suspense fallback={null}>
        <LocalMediaEditor
          node={editing}
          mode={editorMode as "trim" | "frame" | "extract-audio" | "crop"}
          onApply={(output, task) => editorOutputs([output], task)}
          onClose={handleClose}
        />
      </Suspense>
    );
  }

  return null;
}
