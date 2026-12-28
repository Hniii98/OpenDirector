import { useRef, useState, type ReactNode, type RefObject } from "react";

import { request as apiRequest, json as apiJson } from "../../../backend/api.ts";
import type { AssistantModelSelection } from "../../../backend/chat.ts";
import { creationClient } from "../../../backend/creationClient.ts";
import { readFirstEditText, saveFirstEditText } from "../../../backend/firstEditDrafts.ts";
import { imagePresetsFromFields } from "../../assistant/promptSkill.ts";
import type { CanvasNode, CanvasNodeKind } from "../../providers/model.ts";
import type { SettingsModelKind } from "../../providers/ModelServiceForm";
import type { ToolSetup } from "../../providers/ToolModelSetup";
import { CanvasIcon } from "../CanvasIcon";
import type { GenerationJob } from "../generationHistory.ts";
import type { GenerationReferenceControls } from "../GenerationReferenceEditor.tsx";
import { generationEditorPatch, incomingReferenceNodes } from "../generationReferenceContent.ts";
import { NodeComposer } from "../NodeComposer";
import type { PromptOptimizationResult } from "../promptOptimization.ts";
import { TextNodeComposer } from "../TextNodeComposer";
import { TooltipButton } from "../TooltipButton";
import { videoDraftSize } from "../videoDraftSize";
import {
  pinnedPrecheckNodes,
  presetReferenceSources,
} from "../workspaceInteraction.ts";
import { promptSourcesMatch } from "./firstEdit.ts";
import { supportsGenerationComposer } from "./composerKinds.ts";
import type { WorkspaceRuntime } from "./runtimeTypes.ts";

export interface ComposerSlotContext {
  node: CanvasNode;
  rt: WorkspaceRuntime;
  readOnly: boolean;
  expanded: boolean;
}

export type KindComposerRenderers = Partial<
  Record<CanvasNodeKind, (context: ComposerSlotContext) => ReactNode>
>;

export interface GenerationComposerDockProps {
  rt: WorkspaceRuntime;
  readOnly: boolean;
  handoffPending: boolean;
  currentDraft?: GenerationJob;
  assistantModel: RefObject<{
    projectId: string;
    selection: AssistantModelSelection | null;
  } | null>;
  optimizedPrompts: RefObject<Map<string, string>>;
  modelSetupFor: (
    requirement:
      | string
      | WorkspaceRuntime["toolCatalog"]["capabilities"][keyof WorkspaceRuntime["toolCatalog"]["capabilities"]]
      | undefined,
  ) => ToolSetup | undefined;
  onOpenModelSettings: (kind: SettingsModelKind | null) => void;
  onFinalizeDraft: (id: string, confirmed?: string) => Promise<void>;
  onSetFramePicker: (
    picker: ((source: CanvasNode) => void) | undefined,
  ) => void;
  extraComposerKinds?: ReadonlySet<CanvasNodeKind>;
  renderKindComposer?: KindComposerRenderers;
}

export function GenerationComposerDock({
  rt,
  readOnly,
  handoffPending,
  currentDraft,
  assistantModel,
  optimizedPrompts,
  modelSetupFor,
  onOpenModelSettings,
  onFinalizeDraft,
  onSetFramePicker,
  extraComposerKinds,
  renderKindComposer,
}: GenerationComposerDockProps) {
  const {
    backendCatalog,
    cancelServiceRuns,
    command: commit,
    composerElement,
    composerExpanded,
    composerIncoming,
    composerNode: selected,
    composerPromptFocusRequest,
    composerRunning,
    doc,
    generationReferenceControls,
    hasComposer,
    historyRef,
    interacting,
    lockedIds,
    notify,
    persist,
    prepareGeneration,
    referenceTarget,
    references,
    root,
    selectionPresentation,
    setComposerPromptFocusRequest,
    setDismissedComposer,
    setExpandedComposerId,
    setLibraryOpen,
    setPanel,
    spacePressed,
    submissionAssets,
    t,
    toolCatalog,
    toolRevision,
  } = rt;

  const input = useRef<{
    id: string;
    args: Parameters<GenerationReferenceControls["onChange"]>;
    prompt: string;
    copyFailed: boolean;
  } | null>(null);
  const [draft, setDraft] = useState<CanvasNode>();
  const [unapplied, setUnapplied] = useState(() => readFirstEditText(doc.id, "Prompt"));
  const recovery = unapplied && (
    <dialog className="cw-project-dialog" aria-labelledby="unapplied-prompt"
      ref={dialog => { if (dialog && !dialog.open) dialog.showModal(); }}
      onClose={() => {
        saveFirstEditText(doc.id, "Prompt", "");
        setUnapplied("");
      }}>
      <h2 id="unapplied-prompt">{t("canvas.workspace.handoff.promptNotSaved")}</h2>
      <label>
        {t("canvas.workspace.handoff.copyPrompt")}
        <textarea readOnly rows={5} value={unapplied} onFocus={event => event.target.select()} />
      </label>
      <form method="dialog" className="cw-project-dialog-actions">
        <button type="submit">{t("common.close")}</button>
      </form>
    </dialog>
  );
  const composerNode = rt.firstEdit && draft && draft.id === selected?.id ? draft : selected;
  if (
    !hasComposer ||
    !composerNode ||
    !supportsGenerationComposer(composerNode.type, extraComposerKinds)
  ) {
    return recovery;
  }

  const customRenderer = renderKindComposer?.[composerNode.type];
  const run = () => {
    if (!rt.firstEdit) return prepareGeneration(composerNode.id);
    rt.firstEdit([composerNode.id], current => {
      if (current.composerNode?.id === composerNode.id) void current.prepareGeneration(composerNode.id);
    });
  };
  const command: WorkspaceRuntime["command"] = value => {
    if (rt.firstEdit) rt.firstEdit([composerNode.id], current => current.command(value));
    else commit(value);
  };
  const controls: GenerationReferenceControls = generationReferenceControls(composerNode);
  if (rt.firstEdit) {
    controls.uploadDisabled = true;
    controls.onChange = (...args) => {
      const [content, , presetEdited] = args;
      if (input.current && input.current.id !== composerNode.id) return;
      const patch = generationEditorPatch(composerNode, content, presetEdited);
      const prompt = patch.prompt ?? "";
      const copyFailed = !saveFirstEditText(doc.id, "Prompt", prompt);
      if (copyFailed && !input.current?.copyFailed)
        notify(t("assistant.draft.memoryOnly"), { error: true });
      if (!input.current && !rt.firstEdit?.([composerNode.id], current => {
        const target = current.composerNode;
        if (target?.id !== composerNode.id || !input.current) return;
        current.generationReferenceControls(target, input.current.prompt).onChange(...input.current.args);
        input.current = null;
      }, () => {
        if (input.current) setUnapplied(input.current.prompt);
        input.current = null;
        setDraft(undefined);
      }, (basis, snapshot) => {
        const staged = input.current?.args;
        return !!staged && promptSourcesMatch(basis, snapshot, staged[0], staged[1]);
      })) {
        setUnapplied(prompt);
        return;
      }
      input.current = { id: composerNode.id, args, prompt, copyFailed };
      setDraft({ ...composerNode, data: { ...composerNode.data, ...patch } });
    };
    controls.removeReference = source => rt.firstEdit?.([composerNode.id, source.id],
      current => current.generationReferenceControls(composerNode).removeReference(source));
  }
  const hiddenWhileInteracting =
    !composerExpanded &&
    (interacting ||
      references.connecting ||
      spacePressed ||
      !selectionPresentation.visible);

  return (
    <>
      {recovery}
      {composerExpanded && (
        <div
          className="cw-composer-backdrop"
          aria-hidden="true"
          onPointerDown={(event) => {
            event.preventDefault();
            event.stopPropagation();
          }}
          onClick={(event) => {
            event.stopPropagation();
            setExpandedComposerId(null);
          }}
        />
      )}
      <div
        ref={composerElement}
        className="cw-composer-dock"
        data-node-kind={composerNode.type}
        data-preview-controls={readOnly}
        data-expandable="true"
        data-expanded={composerExpanded}
        role={composerExpanded ? "dialog" : undefined}
        aria-modal={composerExpanded ? true : undefined}
        aria-label={
          composerExpanded
            ? t("canvas.workspace.aria.expandedComposer")
            : undefined
        }
        style={
          composerExpanded
            ? undefined
            : {
                ...selectionPresentation.placement?.composer,
                width: selectionPresentation.composerWidth,
                maxHeight: selectionPresentation.composerMaxHeight,
                transform: selectionPresentation.composerTransform,
              }
        }
        data-interacting={hiddenWhileInteracting}
        aria-hidden={hiddenWhileInteracting}
        inert={(readOnly && (!rt.firstEdit || !!customRenderer || composerRunning)) || hiddenWhileInteracting}
        onKeyDownCapture={(event) => {
          if (!composerExpanded || event.nativeEvent.isComposing) return;
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            setExpandedComposerId(null);
            composerElement.current
              ?.querySelector<HTMLButtonElement>(".cw-composer-expand")
              ?.focus({ preventScroll: true });
          } else if (event.key === "Tab") {
            const controls = [
              ...event.currentTarget.querySelectorAll<HTMLElement>(
                'button:not(:disabled),input:not(:disabled),select:not(:disabled),textarea:not(:disabled),[contenteditable="true"],[tabindex="0"]',
              ),
            ].filter(
              (element) =>
                element.getClientRects().length &&
                !element.closest("[hidden],[inert]"),
            );
            const edge = event.shiftKey ? controls[0] : controls.at(-1);
            if (document.activeElement === edge) {
              event.preventDefault();
              (event.shiftKey ? controls.at(-1) : controls[0])?.focus();
            }
          }
        }}
      >
        <div className="cw-composer-window-controls">
          <TooltipButton
            type="button"
            className="cw-composer-expand"
            disabled={composerRunning}
            label={
              composerExpanded
                ? t("canvas.workspace.composer.collapse")
                : t("canvas.workspace.composer.expand")
            }
            aria-label={
              composerExpanded
                ? t("canvas.workspace.composer.collapse")
                : t("canvas.workspace.composer.expand")
            }
            aria-expanded={composerExpanded}
            onPointerDown={(event) => event.preventDefault()}
            onClick={() =>
              setExpandedComposerId(composerExpanded ? null : composerNode.id)
            }
          >
            <CanvasIcon
              name={composerExpanded ? "collapse" : "expand"}
              size={14}
            />
          </TooltipButton>
          <TooltipButton
            className="cw-composer-dismiss"
            disabled={composerRunning}
            label={t("canvas.workspace.composer.close")}
            onClick={() => {
              setExpandedComposerId(null);
              setDismissedComposer(composerNode.id);
              root.current?.focus({ preventScroll: true });
            }}
          >
            <CanvasIcon name="close" size={14} />
          </TooltipButton>
        </div>
        {customRenderer ? (
          customRenderer({
            node: composerNode,
            rt,
            readOnly,
            expanded: composerExpanded,
          })
        ) : composerNode.type === "text" ? (
          <TextNodeComposer
            key={`${composerNode.id}:${toolRevision}`}
            node={composerNode}
            incoming={composerIncoming}
            handoffPending={handoffPending}
            referenceControls={controls}
            models={backendCatalog.generationModels}
            onCheckModels={backendCatalog.refreshAvailability}
            onUpdate={(patch) =>
              command({
                type: "update-node",
                id: composerNode.id,
                patch: { data: patch },
              })
            }
            onRun={run}
            onCancel={() => cancelServiceRuns(composerNode.id)}
            onPickReference={() => {
              setExpandedComposerId(null);
              referenceTarget.current = composerNode.id;
              setLibraryOpen(true);
            }}
            running={composerRunning}
          />
        ) : (
          <NodeComposer
            key={`${composerNode.id}:${toolRevision}`}
            selectedNode={composerNode}
            projectId={doc.id}
            focusRequest={composerPromptFocusRequest}
            preview={readOnly}
            promptFocusBlocked={readOnly || hiddenWhileInteracting}
            onFocusRequestHandled={(request) =>
              setComposerPromptFocusRequest((current) =>
                current &&
                current.projectId === request.projectId &&
                current.nodeId === request.nodeId &&
                current.token === request.token
                  ? null
                  : current,
              )
            }
            previewSpace={
              composerExpanded ? undefined : selectionPresentation.previewSpace
            }
            incomingNodes={composerIncoming}
            speechSubjects={doc.nodes.filter((node) => node.type === "subject" && node.data.subject)}
            onSetSubjectVoice={readOnly ? undefined : (id, defaultSpeechVoice) => {
              const subject = doc.nodes.find((node) => node.id === id)?.data.subject;
              if (subject && !lockedIds.has(id)) command({
                type: "update-node",
                id,
                patch: { data: { subject: { ...subject, defaultSpeechVoice } } },
              });
            }}
            imagePresets={imagePresetsFromFields(
              toolCatalog.capabilities["image-presets"]?.fields,
            )}
            pinnedPrecheck={pinnedPrecheckNodes({
              node: composerNode,
              incoming: composerIncoming,
              assets:
                typeof submissionAssets === "function"
                  ? submissionAssets()
                  : [],
            })}
            presetSources={
              composerNode.type === "image" &&
              (composerNode.data.settings?.imagePreset ?? "none") !== "none"
                ? presetReferenceSources({
                    node: composerNode,
                    incoming: incomingReferenceNodes(doc, composerNode.id, true),
                    assets:
                      typeof submissionAssets === "function"
                        ? submissionAssets()
                        : [],
                  })
                : undefined
            }
            handoffPending={handoffPending}
            referenceControls={controls}
            onUpdate={(patch, previewRatio) =>
              command({
                type: "update-node",
                id: composerNode.id,
                patch: {
                  data: patch,
                  ...(previewRatio &&
                    videoDraftSize(
                      composerNode,
                      previewRatio,
                      creationClient(doc.id).snapshot,
                    )),
                },
              })
            }
            currentDraft={currentDraft}
            onFinalizeDraft={
              backendCatalog.connected && !readOnly
                ? onFinalizeDraft
                : undefined
            }
            onDraftHistory={() => setPanel("history")}
            onRun={run}
            onCancel={() => {
              cancelServiceRuns(composerNode.id);
            }}
            onPickReference={(field) => {
              setExpandedComposerId(null);
              const { onFrame } = generationReferenceControls(composerNode);
              onSetFramePicker(
                () => (source: CanvasNode) => onFrame(source, field),
              );
              setLibraryOpen(true);
            }}
            running={composerRunning}
            lastOptimizedText={optimizedPrompts.current.get(
              `${doc.id}:${composerNode.id}`,
            )}
            onPromptOptimized={(text) => {
              optimizedPrompts.current.set(`${doc.id}:${composerNode.id}`, text);
              notify(
                t("generation.optimize.toast", {
                  shortcut: navigator.platform.includes("Mac")
                    ? "⌘ + Z"
                    : "Ctrl+Z",
                }),
              );
            }}
            onOptimizationNotice={(message, error) => notify(message, { error })}
            onOptimizePrompt={readOnly ? undefined : async (data, signal) => {
              const current = historyRef.current.present;
              const active = assistantModel.current;
              if (active?.projectId !== current.id || !active.selection)
                throw new Error(t("generation.optimize.agentLoading"));
              if (!(await persist(current, false)))
                throw new Error(t("generation.optimize.saveFailed"));
              signal.throwIfAborted();
              return apiRequest<PromptOptimizationResult>(
                `/creation/projects/${current.id}/items/${composerNode.id}/optimize-prompt`,
                {
                  ...apiJson("POST", {
                    ...data,
                    preferredModelId: rt.assistantModels.agent ?? null,
                    assistantModel: active.selection,
                  }),
                  signal,
                },
              );
            }}
            backendModels={backendCatalog.generationModels}
            onCheckModels={backendCatalog.refreshAvailability}
            removeWatermark={backendCatalog.settings?.removeWatermark}
            modelSetupFor={modelSetupFor}
            onConfigureModel={onOpenModelSettings}
          />
        )}
      </div>
    </>
  );
}
