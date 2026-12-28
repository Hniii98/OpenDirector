import {
  Fragment,
  useEffect,
  useId,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
} from "react";
import { CanvasIcon } from "./CanvasIcon";
import { ToolIcon } from "../media-tools/ToolIcon";
import { TooltipButton } from "./TooltipButton";
import { GridSplitOptions, SelectionToolbarMenu } from "./SelectionToolbarMenu";
import {
  buildSelectionToolbarModel,
  GROUP_COLORS,
  type SelectionEditorMode,
  type SelectionToolbarActionInput,
  type ToolbarAction,
} from "./selectionToolbarActions";
import { useT } from "../../i18n/I18nProvider";
import "./node-selection-toolbar.css";

export { GROUP_COLORS, type SelectionEditorMode };

export interface NodeSelectionToolbarProps
  extends Omit<SelectionToolbarActionInput, "t" | "compactVideo"> {
  style?: CSSProperties;
  className?: string;
}

type OpenMenu = {
  nodeId: string;
  actionId: string;
  anchor: HTMLButtonElement;
  initialFocus: "first" | "last";
  grid?: boolean;
  hover?: boolean;
};

export function NodeSelectionToolbar({
  node,
  locked = false,
  canRequestEdit,
  style,
  className = "",
  onTool,
  videoToolStatus,
  maskAction,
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
}: NodeSelectionToolbarProps) {
  const t = useT();
  const toolbar = useRef<HTMLDivElement>(null);
  const menuId = useId();
  const [openMenu, setOpenMenu] = useState<OpenMenu | null>(null);
  const hasMedia = Boolean(node.data.src) && node.data.assetState !== "missing";
  useEffect(() => setOpenMenu(null), [node.id, node.type, locked, hasMedia]);

  const openTimer = useRef<number | null>(null);
  const closeTimer = useRef<number | null>(null);
  const cancelOpen = () => {
    if (openTimer.current !== null) {
      window.clearTimeout(openTimer.current);
      openTimer.current = null;
    }
  };
  const cancelClose = () => {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
      closeTimer.current = null;
    }
  };
  useEffect(
    () => () => {
      cancelOpen();
      cancelClose();
    },
    [],
  );

  const maxWidth = style?.maxWidth;
  const compactVideo =
    node.type === "video" &&
    hasMedia &&
    typeof maxWidth === "number" &&
    maxWidth < 460;

  const model = buildSelectionToolbarModel({
    node,
    locked,
    canRequestEdit,
    compactVideo,
    t,
    onTool,
    videoToolStatus,
    maskAction,
    presets,
    onPreset,
    onEdit,
    onOutput,
    outputBusy,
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
    workflowRunning,
    pipelinePaused,
    onPauseWorkflow,
    onForceRerunPipeline,
    onCancelPipeline,
    onRetryPipeline,
    onOpenPipelineDrawer,
    pipelineBusy,
    onViewGroupPlan,
    onUngroup,
    onLayout,
    onGroupColor,
  });

  if (!model) return null;

  const allActions = model.groups.flatMap((group) => group.actions);
  const menuAction =
    openMenu?.nodeId === node.id
      ? allActions.find(
          (action) =>
            action.id === openMenu.actionId &&
            action.options &&
            !action.disabled,
        )
      : undefined;

  const showMenu = (
    action: ToolbarAction,
    anchor: HTMLButtonElement,
    initialFocus: "first" | "last" = "first",
    hover = false,
  ) => {
    if (action.disabled) return;
    setOpenMenu({
      nodeId: node.id,
      actionId: action.id,
      anchor,
      initialFocus,
      hover,
    });
  };

  const navigate = (event: KeyboardEvent<HTMLDivElement>) => {
    event.stopPropagation();
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    const buttons = [
      ...(toolbar.current?.querySelectorAll<HTMLButtonElement>(
        "button:not(:disabled)",
      ) ?? []),
    ];
    if (!buttons.length) return;
    event.preventDefault();
    const current = buttons.indexOf(
      document.activeElement as HTMLButtonElement,
    );
    const next =
      event.key === "Home"
        ? 0
        : event.key === "End"
          ? buttons.length - 1
          : (current + (event.key === "ArrowLeft" ? -1 : 1) + buttons.length) %
            buttons.length;
    buttons[next]?.focus({ preventScroll: true });
    buttons[next]?.scrollIntoView({ block: "nearest", inline: "nearest" });
  };

  return (
    <>
      <div
        ref={toolbar}
        role="toolbar"
        aria-label={t("canvas.selection.toolbar")}
        aria-orientation="horizontal"
        data-node-id={node.id}
        data-node-kind={node.type}
        className={`cw-selection-toolbar nodrag nopan nowheel ${className}`}
        style={style}
        onPointerDown={(event) => event.stopPropagation()}
        onClick={(event) => event.stopPropagation()}
        onDoubleClick={(event) => event.stopPropagation()}
        onWheel={(event) => event.stopPropagation()}
        onKeyDown={navigate}
      >
        {model.groups.map((group, index) => (
          <div
            className={`cw-selection-toolbar-group${group.className ? ` ${group.className}` : ""}`}
            key={group.id}
          >
            {index > 0 && (
              <span
                className="cw-selection-toolbar-separator"
                aria-hidden="true"
              />
            )}
            {group.actions.map((action) => (
              <TooltipButton
                key={action.id}
                data-action={action.id}
                aria-label={action.label}
                aria-haspopup={
                  action.options
                    ? menuAction?.id === action.id && openMenu?.grid
                      ? "dialog"
                      : "menu"
                    : action.ariaHasPopup
                }
                aria-expanded={
                  action.options ? menuAction?.id === action.id : undefined
                }
                aria-controls={
                  menuAction?.id === action.id ? menuId : undefined
                }
                shortcut={
                  action.id === "output"
                    ? navigator.platform.includes("Mac")
                      ? "⌘ Enter"
                      : "Ctrl Enter"
                    : undefined
                }
                label={
                  action.lockedDisabled
                    ? t("canvas.selection.locked", { label: action.label })
                    : action.label
                }
                tooltipSide="top"
                showTooltip={Boolean(action.iconOnly || action.lockedDisabled)}
                className={`${action.iconOnly ? "is-icon-only" : ""}${action.destructive ? " is-destructive" : ""}`}
                disabled={action.disabled}
                onClick={(event) => {
                  cancelOpen();
                  cancelClose();
                  if (action.options) {
                    if (menuAction?.id === action.id && !openMenu?.hover)
                      setOpenMenu(null);
                    else showMenu(action, event.currentTarget);
                  } else {
                    setOpenMenu(null);
                    action.run?.();
                  }
                }}
                onMouseEnter={(event) => {
                  if (!action.options || action.disabled) return;
                  cancelClose();
                  cancelOpen();
                  const anchor = event.currentTarget;
                  if (openMenu?.actionId === action.id) return;
                  openTimer.current = window.setTimeout(() => {
                    openTimer.current = null;
                    showMenu(action, anchor, "first", true);
                  }, 120);
                }}
                onMouseLeave={() => {
                  cancelOpen();
                  if (openMenu?.hover && openMenu.actionId === action.id) {
                    cancelClose();
                    closeTimer.current = window.setTimeout(() => {
                      closeTimer.current = null;
                      setOpenMenu(null);
                    }, 180);
                  }
                }}
                onFocus={() => cancelOpen()}
                onKeyDown={(event) => {
                  if (
                    !action.options ||
                    !["ArrowDown", "ArrowUp"].includes(event.key)
                  )
                    return;
                  event.preventDefault();
                  event.stopPropagation();
                  cancelOpen();
                  showMenu(
                    action,
                    event.currentTarget,
                    event.key === "ArrowUp" ? "last" : "first",
                  );
                }}
              >
                {action.glyph ? (
                  <ToolIcon name={action.glyph} size={18} />
                ) : (
                  <CanvasIcon name={action.icon} size={16} />
                )}
                {!action.iconOnly && <span>{action.label}</span>}
                {action.options && !action.iconOnly && (
                  <CanvasIcon name="chevronDown" size={12} />
                )}
              </TooltipButton>
            ))}
          </div>
        ))}
      </div>
      {openMenu && menuAction && (
        <SelectionToolbarMenu
          key={`${node.id}-${menuAction.id}`}
          anchor={openMenu.anchor}
          nodeKind={node.type}
          id={menuId}
          label={
            openMenu.grid ? t("canvas.selection.gridSplit") : menuAction.label
          }
          role={openMenu.grid ? "dialog" : "menu"}
          initialFocus={openMenu.initialFocus}
          focusOnMount={!openMenu.hover}
          onPointerEnter={cancelClose}
          onPointerLeave={() => {
            if (!openMenu.hover) return;
            cancelClose();
            closeTimer.current = window.setTimeout(() => {
              closeTimer.current = null;
              setOpenMenu(null);
            }, 180);
          }}
          onClose={() => setOpenMenu(null)}
        >
          {openMenu.grid ? (
            <GridSplitOptions
              onCancel={() => {
                setOpenMenu(null);
                openMenu.anchor.focus({ preventScroll: true });
              }}
              onConfirm={(rows, columns) => {
                setOpenMenu(null);
                onGridSplit?.(rows, columns);
              }}
            />
          ) : (
            menuAction.options?.map((option) => (
              <Fragment key={option.id}>
                {option.section && (
                  <div
                    className="cw-selection-section"
                    role="separator"
                    aria-label={option.section}
                  >
                    {option.section}
                  </div>
                )}
                <TooltipButton
                  data-action={option.id}
                  role={
                    option.checked === undefined ? "menuitem" : "menuitemradio"
                  }
                  aria-checked={option.checked}
                  aria-label={option.label}
                  aria-description={
                    option.setup ? t("canvas.selection.setup") : option.description
                  }
                  label={
                    option.lockedDisabled
                      ? t("canvas.selection.locked", { label: option.label })
                      : option.disabled
                        ? t("canvas.selection.unavailable", {
                            label: option.label,
                          })
                        : (option.description ?? option.label)
                  }
                  tooltipSide="right"
                  showTooltip={Boolean(option.disabled || option.lockedDisabled)}
                  disabled={Boolean(option.disabled)}
                  className={`cw-selection-menu-item${option.destructive ? " is-destructive" : ""}`}
                  onClick={() => {
                    if (option.grid)
                      setOpenMenu({ ...openMenu, grid: true, hover: false });
                    else {
                      setOpenMenu(null);
                      option.run?.();
                    }
                  }}
                >
                  {option.swatch !== undefined ? (
                    <span
                      className={`cw-selection-swatch${option.swatch ? "" : " is-default"}`}
                      style={
                        option.swatch ? { background: option.swatch } : undefined
                      }
                      aria-hidden="true"
                    />
                  ) : (
                    <CanvasIcon name={option.icon} size={17} />
                  )}
                  <span>
                    <span>{option.label}</span>
                    {option.description && <small>{option.description}</small>}
                  </span>
                  {option.setup && (
                    <span className="cw-selection-setup-badge">
                      {t("canvas.selection.setup")}
                    </span>
                  )}
                  {(option.grid || option.setup) && (
                    <CanvasIcon name="chevronRight" size={13} />
                  )}
                  {option.checked && <CanvasIcon name="check" size={14} />}
                </TooltipButton>
              </Fragment>
            ))
          )}
        </SelectionToolbarMenu>
      )}
    </>
  );
}
