import type { CanvasNode, CanvasNodeKind } from "../providers/model";
import { hasWebMotionContent } from "../motion/motionWebDoc.ts";
import type { GroupLayout } from "./operations";
import type { CanvasToolId } from "../media-tools/toolCatalog";
import type { ToolGlyphName } from "../media-tools/toolGlyphs";
import type { MessageKey } from "../../i18n/messages";

export type SelectionEditorMode =
  | "default"
  | "trim"
  | "frame"
  | "extract-audio";

export const MAX_PRIMARY_TOOLBAR_ACTIONS = 5;

export const GROUP_COLORS: readonly [string, MessageKey][] = [
  ["", "canvas.selection.group.colorDefault"],
  ["#8b8f9a", "canvas.selection.group.colorGray"],
  ["#e5484d", "canvas.selection.group.colorRed"],
  ["#f76b15", "canvas.selection.group.colorOrange"],
  ["#ffc53d", "canvas.selection.group.colorYellow"],
  ["#30a46c", "canvas.selection.group.colorGreen"],
  ["#3e63dd", "canvas.selection.group.colorBlue"],
  ["#8e4ec6", "canvas.selection.group.colorPurple"],
];

export interface ToolbarMenuOption {
  id: string;
  label: string;
  icon: string;
  description?: string;
  setup?: boolean;
  section?: string;
  run?: () => void;
  grid?: boolean;
  disabled?: boolean;
  lockedDisabled?: boolean;
  destructive?: boolean;
  swatch?: string;
  checked?: boolean;
}

export interface ToolbarAction {
  id: string;
  label: string;
  icon: string;
  glyph?: ToolGlyphName;
  run?: () => void;
  options?: ToolbarMenuOption[];
  disabled?: boolean;
  lockedDisabled?: boolean;
  iconOnly?: boolean;
  destructive?: boolean;
  ariaHasPopup?: "menu" | "dialog";
}

export interface ToolbarActionGroup {
  id: string;
  actions: ToolbarAction[];
  className?: string;
}

export interface SelectionToolbarModel {
  groups: ToolbarActionGroup[];
  primaryCount: number;
}

export type SelectionToolbarTranslator = (
  key: MessageKey,
  params?: Record<string, string | number>,
) => string;

export interface SelectionToolbarActionInput {
  node: CanvasNode;
  locked?: boolean;
  canRequestEdit?: boolean;
  compactVideo?: boolean;
  t: SelectionToolbarTranslator;
  onTool?: (tool: CanvasToolId) => void;
  maskAction?: "apply" | "original" | "mask-only";
  videoToolStatus?: (
    tool: CanvasToolId,
  ) => { setup: true } | { reason: string } | undefined;
  presets?: readonly { value: string | number; label: string }[];
  onPreset?: (preset: string) => void;
  onEdit?: (mode: SelectionEditorMode) => void;
  onOutput?: () => void;
  outputBusy?: boolean;
  onCaptureFrame?: (position: "first" | "last") => void;
  onGridSplit?: (rows: number, columns: number) => void;
  onPreview?: () => void;
  onDownload?: () => void;
  onAssistant?: () => void;
  onExpand?: () => void;
  onRename?: () => void;
  onDuplicate?: () => void;
  onDelete?: () => void;
  onRunWorkflow?: () => void;
  workflowRunning?: boolean;
  pipelinePaused?: boolean;
  onPauseWorkflow?: () => void;
  onForceRerunPipeline?: () => void;
  onCancelPipeline?: () => void;
  onRetryPipeline?: () => void;
  onOpenPipelineDrawer?: () => void;
  pipelineBusy?: boolean;
  onViewGroupPlan?: () => void;
  onUngroup?: () => void;
  onLayout?: (layout: GroupLayout) => void;
  onGroupColor?: (color: string) => void;
}

const MEDIA_KINDS: ReadonlySet<CanvasNodeKind> = new Set([
  "image",
  "video",
  "audio",
  "file",
]);

const EDIT_LABELS: Partial<Record<CanvasNodeKind, MessageKey>> = {
  text: "canvas.selection.edit.text",
  timeline: "canvas.selection.edit.timeline",
  motion: "canvas.selection.edit.motion",
  stack: "canvas.selection.edit.stack",
  tool: "canvas.selection.edit.tool",
  external: "canvas.selection.edit.external",
};

const IMAGE_AI_SECONDARY_TOOLS: readonly [CanvasToolId, MessageKey, string][] =
  [
    ["outpaint", "canvas.selection.tool.outpaint", "expand"],
    ["image-hd", "canvas.selection.tool.upscale", "image"],
    ["cutout", "canvas.selection.tool.cutout", "subject"],
    ["panorama", "canvas.selection.tool.panorama", "expand"],
    ["view-control", "canvas.selection.multiAngle", "rotate"],
    ["lighting", "canvas.selection.lighting", "palette"],
  ];

const IMAGE_MARKETING_TOOLS: readonly [CanvasToolId, MessageKey, string][] = [
  ["multi-size", "canvas.selection.multiSize", "expand"],
  ["layer-decompose", "canvas.selection.layerDecompose", "stack"],
  ["product-replacement", "canvas.selection.productReplacement", "image"],
  ["dynamic-poster", "canvas.selection.dynamicPoster", "video"],
];

function presetIcon(value: string | number): string {
  if (value === "multi-camera") return "camera";
  if (value === "storyboard") return "grid";
  if (value === "face-three-view") return "face";
  if (value === "product-three-view") return "product";
  return "subject";
}

function attachSection(
  section: string,
  options: ToolbarMenuOption[],
): ToolbarMenuOption[] {
  const available = options.filter(
    (option) => !option.disabled || option.lockedDisabled,
  );
  if (!available.length) return [];
  return options.map((option, index) =>
    index === 0 ? { ...option, section } : option,
  );
}

export function buildSelectionToolbarModel(
  input: SelectionToolbarActionInput,
): SelectionToolbarModel | null {
  const {
    node,
    locked = false,
    canRequestEdit = false,
    compactVideo = false,
    t,
    onTool,
    maskAction,
    videoToolStatus,
    presets = [],
    onPreset,
    onEdit,
    onOutput,
    outputBusy = false,
    onCaptureFrame,
    onGridSplit,
    onPreview,
    onDownload,
    onAssistant,
    onExpand,
    onRename,
    onDuplicate,
    onDelete,
    onRunWorkflow,
    workflowRunning = false,
    pipelinePaused = false,
    onPauseWorkflow,
    onForceRerunPipeline,
    onCancelPipeline,
    onRetryPipeline,
    onOpenPipelineDrawer,
    pipelineBusy = false,
    onViewGroupPlan,
    onUngroup,
    onLayout,
    onGroupColor,
  } = input;

  const hasMedia = Boolean(node.data.src) && node.data.assetState !== "missing";
  const hasNodeActions = !MEDIA_KINDS.has(node.type) || hasMedia;
  if (!hasNodeActions) return null;

  const toolOption = (
    tool: CanvasToolId,
    label: string,
    icon: string,
    description?: string,
  ): ToolbarMenuOption => ({
    id: tool,
    label,
    icon,
    description,
    run: () => onTool?.(tool),
    disabled: !onTool || locked,
    lockedDisabled: Boolean(onTool && locked),
  });

  const videoToolOption = (
    id: CanvasToolId,
    label: MessageKey,
    icon: string,
  ): ToolbarMenuOption => {
    const status = videoToolStatus?.(id);
    return {
      ...toolOption(id, t(label), icon),
      setup: Boolean(status && "setup" in status),
      description: status && "reason" in status ? status.reason : undefined,
    };
  };

  const primary: ToolbarAction[] = [];
  const outputs: ToolbarAction[] = [];
  const overflow: ToolbarAction[] = [];

  const pushMenu = (
    target: ToolbarAction[],
    id: string,
    label: string,
    icon: string,
    options: ToolbarMenuOption[],
    extra?: { glyph?: ToolGlyphName; iconOnly?: boolean; lockMenu?: boolean },
  ) => {
    if (!options.length) return;
    if (extra?.lockMenu) {
      if (!options.some((option) => !option.disabled || option.lockedDisabled)) {
        return;
      }
      target.push({
        id,
        label,
        icon,
        glyph: extra.glyph,
        iconOnly: extra.iconOnly,
        options,
        disabled: locked,
        lockedDisabled: locked,
      });
      return;
    }
    const allDisabled = options.every((option) => option.disabled);
    const allLocked =
      allDisabled && options.every((option) => option.lockedDisabled);
    target.push({
      id,
      label,
      icon,
      glyph: extra?.glyph,
      iconOnly: extra?.iconOnly,
      options,
      disabled: allDisabled,
      lockedDisabled: allLocked,
    });
  };

  const pushMoreMenu = (options: ToolbarMenuOption[]) => {
    if (!options.length) return;
    pushMenu(overflow, "more", t("common.more"), "more", options, {
      iconOnly: true,
    });
  };

  const buildStandardMoreOptions = (includeDownload: boolean): ToolbarMenuOption[] => {
    const items: ToolbarMenuOption[] = [];
    if (includeDownload && onDownload) {
      items.push({
        id: "download",
        label: t("common.download"),
        icon: "download",
        run: onDownload,
      });
    }
    if (onRename) {
      items.push({
        id: "rename",
        label: t("common.rename"),
        icon: "pencil",
        run: onRename,
        disabled: locked,
        lockedDisabled: locked,
      });
    }
    if (onDuplicate) {
      items.push({
        id: "duplicate",
        label: t("canvas.selection.duplicate"),
        icon: "duplicate",
        run: onDuplicate,
      });
    }
    if (onDelete) {
      items.push({
        id: "delete",
        label: t("canvas.selection.deleteNode"),
        icon: "trash",
        run: onDelete,
        destructive: true,
        disabled: locked,
        lockedDisabled: locked,
      });
    }
    return items;
  };

  if (node.type === "group") {
    if (onRunWorkflow) {
      const label: MessageKey = workflowRunning
        ? "canvas.selection.group.running"
        : pipelinePaused
          ? "canvas.pipeline.action.resume"
          : "canvas.pipeline.action.run";
      primary.push({
        id: "run-workflow",
        label: t(label),
        icon: "play",
        run: onRunWorkflow,
        disabled: Boolean(workflowRunning || pipelineBusy || locked),
        lockedDisabled: Boolean(!workflowRunning && !pipelineBusy && locked),
      });
    }

    const pipelineOptions: ToolbarMenuOption[] = [];
    if (onPauseWorkflow && !pipelinePaused) {
      pipelineOptions.push({
        id: "pause-workflow",
        label: t("canvas.pipeline.action.pause"),
        icon: "pause",
        run: onPauseWorkflow,
        disabled: Boolean(pipelineBusy),
      });
    }
    if (onCancelPipeline) {
      pipelineOptions.push({
        id: "cancel-pipeline",
        label: t("canvas.pipeline.action.cancel"),
        icon: "close",
        run: onCancelPipeline,
        disabled: Boolean(pipelineBusy),
        destructive: true,
      });
    }
    if (onRetryPipeline) {
      pipelineOptions.push({
        id: "retry-pipeline",
        label: t("canvas.pipeline.action.retryFailed"),
        icon: "rotate",
        run: onRetryPipeline,
        disabled: Boolean(pipelineBusy || locked),
        lockedDisabled: Boolean(!pipelineBusy && locked),
      });
    }
    if (onForceRerunPipeline) {
      pipelineOptions.push({
        id: "force-rerun-pipeline",
        label: t("canvas.pipeline.action.forceAll"),
        icon: "rotate",
        run: onForceRerunPipeline,
        disabled: Boolean(workflowRunning || pipelineBusy || locked),
        lockedDisabled: Boolean(!workflowRunning && !pipelineBusy && locked),
      });
    }
    if (onOpenPipelineDrawer) {
      pipelineOptions.push({
        id: "pipeline-drawer",
        label: t("canvas.pipeline.action.details"),
        icon: "history",
        run: onOpenPipelineDrawer,
      });
    }
    if (onViewGroupPlan) {
      pipelineOptions.push({
        id: "view-group-plan",
        label: t("canvas.selection.group.viewPlan"),
        icon: "text",
        run: onViewGroupPlan,
      });
    }
    pushMenu(
      primary,
      "group-pipeline",
      t("canvas.selection.group.pipelineActions"),
      "history",
      pipelineOptions,
    );

    const appearanceOptions: ToolbarMenuOption[] = [];
    if (onLayout) {
      appearanceOptions.push(
        ...attachSection(t("canvas.selection.group.layout"), [
          {
            id: "grid",
            label: t("canvas.selection.group.layoutGrid"),
            icon: "grid",
            run: () => onLayout("grid"),
          },
          {
            id: "row",
            label: t("canvas.selection.group.layoutRow"),
            icon: "referenceArrowsHorizontal",
            run: () => onLayout("row"),
          },
          {
            id: "column",
            label: t("canvas.selection.group.layoutColumn"),
            icon: "referenceArrowsVertical",
            run: () => onLayout("column"),
          },
        ]),
      );
    }
    if (onGroupColor) {
      appearanceOptions.push(
        ...attachSection(
          t("canvas.selection.group.color"),
          GROUP_COLORS.map(([color, label]) => ({
            id: `color-${color || "default"}`,
            label: t(label),
            icon: "palette",
            swatch: color,
            checked: (node.color ?? "") === color,
            run: () => onGroupColor(color),
          })),
        ),
      );
    }
    pushMenu(
      primary,
      "group-appearance",
      t("canvas.selection.group.appearance"),
      "palette",
      appearanceOptions,
      { lockMenu: true },
    );

    const groupMore: ToolbarMenuOption[] = [];
    if (onDownload) {
      groupMore.push({
        id: "download",
        label: t("canvas.selection.group.download"),
        icon: "download",
        run: onDownload,
      });
    }
    if (onUngroup) {
      groupMore.push({
        id: "ungroup",
        label: t("canvas.selection.group.ungroup"),
        icon: "group",
        run: onUngroup,
        disabled: locked,
        lockedDisabled: locked,
      });
    }
    pushMoreMenu(groupMore);
  } else if (node.type === "image") {
    if (onTool) {
      primary.push({
        id: "smart-edit",
        label: t("canvas.selection.tool.smartEdit"),
        icon: "sparkle",
        glyph: "smart-edit",
        run: () => onTool("smart-edit"),
        disabled: locked,
        lockedDisabled: locked,
      });
    }

    const imageMenuOptions: ToolbarMenuOption[] = [
      ...attachSection(
        t("canvas.selection.section.imageAi"),
        IMAGE_AI_SECONDARY_TOOLS.map(([tool, labelKey, icon]) =>
          toolOption(tool, t(labelKey), icon),
        ),
      ),
      ...(presets.length && onPreset
        ? attachSection(
            t("canvas.selection.presets"),
            presets.map(({ value, label }) => ({
              id: String(value),
              label,
              icon: presetIcon(value),
              run: () => onPreset(String(value)),
              disabled: locked,
              lockedDisabled: locked,
            })),
          )
        : []),
      ...attachSection(
        t("canvas.selection.marketing"),
        IMAGE_MARKETING_TOOLS.map(([tool, labelKey, icon]) =>
          toolOption(tool, t(labelKey), icon),
        ),
      ),
      ...attachSection(t("canvas.selection.section.localTools"), [
        toolOption(
          "inpainting-remove",
          t("canvas.selection.inpaintRemove"),
          "edit",
        ),
        toolOption("composition", t("canvas.selection.cropCompose"), "crop"),
        {
          id: "grid-split",
          label: t("canvas.selection.gridSplit"),
          icon: "grid",
          grid: true,
          disabled: !onGridSplit || locked,
          lockedDisabled: Boolean(onGridSplit && locked),
        },
        toolOption("annotation", t("canvas.selection.annotate"), "pencil"),
      ]),
    ];

    pushMenu(primary, "tools", t("canvas.selection.tools"), "tool", imageMenuOptions, {
      glyph: "tools",
      lockMenu: true,
    });

    if (onAssistant) {
      primary.push({
        id: "assistant",
        label: t("canvas.selection.assistant"),
        icon: "sparkle",
        glyph: "assistant",
        run: onAssistant,
      });
    }
    if (onPreview) {
      outputs.push({
        id: "preview",
        label: t("canvas.selection.previewFullscreen"),
        icon: "fullscreen",
        run: onPreview,
        iconOnly: true,
      });
    }
    pushMoreMenu(buildStandardMoreOptions(true));
  } else if (node.type === "video") {
    pushMenu(
      primary,
      "video-cut",
      t("canvas.selection.video.cut"),
      "trim",
      [
        {
          id: "video-trim",
          label: t("canvas.selection.trimVideo"),
          icon: "trim",
          run: () => onEdit?.("trim"),
          disabled: !onEdit || locked,
          lockedDisabled: Boolean(onEdit && locked),
        },
        videoToolOption("video-crop", "canvas.selection.videoCrop", "crop"),
        {
          id: "capture-first",
          label: t("canvas.selection.firstFrame"),
          icon: "image",
          run: () => onCaptureFrame?.("first"),
          disabled: !onCaptureFrame || locked,
          lockedDisabled: Boolean(onCaptureFrame && locked),
        },
        {
          id: "capture-last",
          label: t("canvas.selection.lastFrame"),
          icon: "image",
          run: () => onCaptureFrame?.("last"),
          disabled: !onCaptureFrame || locked,
          lockedDisabled: Boolean(onCaptureFrame && locked),
        },
        {
          id: "capture-custom",
          label: t("canvas.selection.customFrame"),
          icon: "camera",
          run: () => onEdit?.("frame"),
          disabled: !onEdit || locked,
          lockedDisabled: Boolean(onEdit && locked),
        },
      ],
      { lockMenu: true, iconOnly: compactVideo },
    );

    const subjects: ToolbarMenuOption[] = [];
    if (maskAction !== "original" && maskAction !== "mask-only") {
      subjects.push(
        videoToolOption("video-matting", "canvas.selection.videoMatting", "subject"),
      );
    }
    if (maskAction === "apply" || maskAction === "original") {
      subjects.push(
        videoToolOption(
          "video-mask-composite",
          maskAction === "original"
            ? "canvas.selection.applyOriginal"
            : "canvas.selection.maskComposite",
          "stack",
        ),
      );
    }
    if (maskAction !== "original" && maskAction !== "mask-only") {
      subjects.push(
        videoToolOption("video-depth-capture", "canvas.selection.depthCapture", "subject"),
        videoToolOption(
          "video-structure-reference",
          "canvas.selection.structureReference",
          "subject",
        ),
        videoToolOption("video-blockout", "canvas.selection.videoBlockout", "subject"),
      );
    }

    const enhanceOptions: ToolbarMenuOption[] = [
      ...attachSection(t("canvas.selection.video.quality"), [
        videoToolOption("video-upscale", "canvas.selection.tool.upscale", "video"),
        videoToolOption(
          "video-frame-interpolation",
          "canvas.selection.frameInterpolation",
          "video",
        ),
        videoToolOption("video-compress", "tools.compression.title", "video"),
      ]),
      ...attachSection(t("canvas.selection.video.rewrite"), [
        videoToolOption("video-extend", "canvas.selection.tool.videoExtend", "clock"),
        videoToolOption(
          "video-partial-reshoot",
          "canvas.selection.tool.videoReshoot",
          "camera",
        ),
        videoToolOption("video-edit", "canvas.selection.tool.videoEdit", "edit"),
        videoToolOption(
          "video-subtitle-erasure",
          "canvas.selection.subtitleErase",
          "text",
        ),
      ]),
      ...attachSection(t("canvas.selection.video.structure"), subjects),
      ...attachSection(t("canvas.selection.video.sound"), [
        {
          id: "extract-audio",
          label: t("canvas.selection.extractAudio"),
          icon: "audio",
          description: t("canvas.selection.extractAudioHint"),
          run: () => onEdit?.("extract-audio"),
          disabled: !onEdit || locked,
          lockedDisabled: Boolean(onEdit && locked),
        },
        toolOption(
          "audio-separation",
          t("canvas.selection.separateTrack"),
          "sliders",
          t("canvas.selection.separateTrackHint"),
        ),
        toolOption("audio-transcribe", t("localModels.transcribeTitle"), "text"),
      ]),
    ];

    pushMenu(
      primary,
      "video-enhance",
      t("canvas.selection.video.enhanceAndAudio"),
      "sliders",
      enhanceOptions,
      { lockMenu: true, iconOnly: compactVideo },
    );

    if (onAssistant) {
      primary.push({
        id: "assistant",
        label: t("canvas.selection.assistant"),
        icon: "sparkle",
        glyph: "assistant",
        iconOnly: compactVideo,
        run: onAssistant,
      });
    }
    if (onPreview) {
      outputs.push({
        id: "preview",
        label: t("canvas.selection.previewFullscreen"),
        icon: "fullscreen",
        run: onPreview,
        iconOnly: true,
      });
    }
    pushMoreMenu(buildStandardMoreOptions(true));
  } else if (node.type === "audio") {
    if (onEdit) {
      primary.push({
        id: "audio-trim",
        label: t("canvas.selection.trimAudio"),
        icon: "trim",
        run: () => onEdit("trim"),
        disabled: locked,
        lockedDisabled: locked,
      });
    }
    pushMenu(
      primary,
      "audio-tools",
      t("canvas.selection.audio.tools"),
      "audio",
      [
        toolOption(
          "audio-separation",
          t("canvas.selection.separateTrack"),
          "sliders",
          t("canvas.selection.separateTrackHint"),
        ),
        toolOption("audio-transcribe", t("localModels.transcribeTitle"), "text"),
      ],
      { lockMenu: true },
    );
    if (onAssistant) {
      primary.push({
        id: "assistant",
        label: t("canvas.selection.assistant"),
        icon: "sparkle",
        glyph: "assistant",
        run: onAssistant,
      });
    }
    if (onPreview) {
      outputs.push({
        id: "preview",
        label: t("canvas.selection.previewFullscreen"),
        icon: "fullscreen",
        run: onPreview,
        iconOnly: true,
      });
    }
    pushMoreMenu(buildStandardMoreOptions(true));
  } else if (node.type === "motion") {
    const hasMotionWeb = hasWebMotionContent(node.data.motion?.web);
    if (onEdit) {
      primary.push({
        id: "edit",
        label: t("canvas.selection.edit.motion"),
        icon: "motion",
        run: () => onEdit("default"),
        disabled: locked && !canRequestEdit,
        lockedDisabled: locked && !canRequestEdit,
      });
    }
    if (onOutput) {
      primary.push({
        id: "output",
        label: t("motion.toolbar.exportVideo"),
        icon: "arrowUp",
        run: onOutput,
        disabled: locked || outputBusy || !hasMotionWeb,
        lockedDisabled: Boolean(!outputBusy && hasMotionWeb && locked),
      });
    }
    if (onAssistant) {
      primary.push({
        id: "assistant",
        label: t("canvas.selection.assistant"),
        icon: "sparkle",
        glyph: "assistant",
        run: onAssistant,
      });
    }
    if (onPreview && (hasMotionWeb || hasMedia)) {
      outputs.push({
        id: "preview",
        label: t("canvas.selection.previewFullscreen"),
        icon: "fullscreen",
        run: onPreview,
        iconOnly: true,
      });
    }
    pushMoreMenu(buildStandardMoreOptions((hasMotionWeb || hasMedia) && !outputBusy));
  } else {
    if (node.type === "timeline" && onOutput) {
      primary.push({
        id: "output",
        label: t("timeline.output.title"),
        icon: "arrowUp",
        run: onOutput,
        disabled: locked || outputBusy,
        lockedDisabled: Boolean(!outputBusy && locked),
      });
    }
    const editLabel = EDIT_LABELS[node.type];
    if (editLabel && onEdit) {
      primary.push({
        id: "edit",
        label: t(editLabel),
        icon: node.type,
        run: () => onEdit("default"),
        disabled: locked && !canRequestEdit,
        lockedDisabled: locked && !canRequestEdit,
      });
    }
    if (onAssistant) {
      primary.push({
        id: "assistant",
        label: t("canvas.selection.assistant"),
        icon: "sparkle",
        glyph: "assistant",
        run: onAssistant,
      });
    }
    if (onPreview && hasMedia) {
      outputs.push({
        id: "preview",
        label:
          node.type === "file"
            ? t("canvas.selection.previewFile")
            : t("canvas.selection.previewFullscreen"),
        icon: "fullscreen",
        run: onPreview,
        iconOnly: true,
      });
    }
    pushMoreMenu(buildStandardMoreOptions(hasMedia || node.type === "text"));
  }

  const groups: ToolbarActionGroup[] = [];
  if (primary.length) groups.push({ id: "primary", actions: primary });
  if (outputs.length) groups.push({ id: "outputs", actions: outputs });
  if (overflow.length) groups.push({ id: "overflow", actions: overflow });
  if (onExpand && node.type === "text") {
    groups.push({
      id: "expand",
      className: "cw-selection-toolbar-expand",
      actions: [
        {
          id: "expand",
          label: t("canvas.selection.expandText"),
          icon: "expand",
          iconOnly: true,
          ariaHasPopup: "dialog",
          run: onExpand,
        },
      ],
    });
  }

  if (!groups.length) return null;
  const primaryCount = groups.reduce(
    (sum, group) => sum + group.actions.length,
    0,
  );
  return { groups, primaryCount };
}
