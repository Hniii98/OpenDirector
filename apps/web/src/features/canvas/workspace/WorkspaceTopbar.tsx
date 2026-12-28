import type { ReactNode, RefObject } from "react";

import openDirectorLogoAnimation from "../../../assets/open_director_logo_anim.gif";
import { errorMessage } from "../../../backend/api.ts";
import type { EditingState } from "../../../backend/editSession.ts";
import { openWorkspaceProject, workspaceProjection } from "../../../backend/workspace";
import type { Translate } from "../../../i18n/I18nProvider.tsx";
import type { Locale } from "../../../i18n/types.ts";
import type { CanvasNode } from "../../providers/model.ts";
import { CanvasIcon } from "../CanvasIcon";
import { UpdateIndicator } from "../DesktopUpdates";
import { NodeInfoButton } from "../NodeInfoButton";
import { projectDisplayName } from "../projectDisplayName";
import { ProjectSelector } from "../ProjectSelector";
import type { WorkspaceMode } from "../workspaceMode";
import type { EditSession } from "./EditSession.tsx";
import type { Panel } from "./workspaceChrome.tsx";
import { IconButton } from "./workspaceChrome.tsx";
import { focusAfterModeChange, preserveModeInput } from "./WorkspaceModeSwitch";

export interface WorkspaceTopbarProps {
  docId: string;
  docTitle: string;
  docDefaultNameIndex?: number | null;
  docNodes: CanvasNode[];
  editProjectNameId: string | null;
  readOnly: boolean;
  ready: boolean;
  switching: boolean;
  projectRenaming: boolean;
  locale: Locale;
  setLocale: (locale: Locale) => void;
  t: Translate;
  workspaceMode: WorkspaceMode;
  editing: CanvasNode | null;
  modeSwitch: ReactNode;
  editingState?: EditingState;
  editSession: EditSession;
  saveStatus: { state: string };
  saveStatusText: string;
  desktop: boolean;
  desktopSidebarOpen: boolean;
  switchingStatus: string;
  collabSource: "external" | "agent" | null;
  panel: Panel;
  assetListAnchor: RefObject<HTMLSpanElement | null>;
  importInput: RefObject<HTMLInputElement | null>;
  root: RefObject<HTMLDivElement | null>;
  assistantMobile: boolean;
  onEnableFloatingAssistant: () => void;
  onSetAssistantOpen: (open: boolean) => void;
  onChangeWorkspaceMode: (mode: WorkspaceMode) => void;
  onRequestCanvasEntry: () => boolean | Promise<boolean>;
  onSelectProject: (read: () => ReturnType<typeof openWorkspaceProject>) => Promise<boolean>;
  onHome: () => void;
  onCreateProject: () => void;
  onOpenExamples: () => void;
  onRenameCurrent: (name: string) => Promise<void>;
  onRenameProject: (project: Parameters<typeof openWorkspaceProject>[0], name: string) => Promise<void>;
  onDeleteProject: (project: Parameters<typeof openWorkspaceProject>[0]) => Promise<void>;
  onExportDocument: () => void;
  onInstallDocument: (next: Awaited<ReturnType<ReturnType<typeof workspaceProjection>["open"]>>) => void;
  onResetSaveStatus: () => void;
  onNotify: (message: string) => void;
  onTogglePanel: (panel: Panel) => void;
  onPersistForSearch: () => Promise<boolean>;
  onImportDocument: (file: File) => void;
  onOpenSettings: () => void;
}

export function WorkspaceTopbar({
  docId,
  docTitle,
  docDefaultNameIndex,
  docNodes,
  editProjectNameId,
  readOnly,
  ready,
  switching,
  projectRenaming,
  locale,
  setLocale,
  t,
  workspaceMode,
  editing,
  modeSwitch,
  editingState,
  editSession,
  saveStatus,
  saveStatusText,
  desktop,
  desktopSidebarOpen,
  switchingStatus,
  collabSource,
  panel,
  assetListAnchor,
  importInput,
  root,
  assistantMobile,
  onEnableFloatingAssistant,
  onSetAssistantOpen,
  onChangeWorkspaceMode,
  onRequestCanvasEntry,
  onSelectProject,
  onHome,
  onCreateProject,
  onOpenExamples,
  onRenameCurrent,
  onRenameProject,
  onDeleteProject,
  onExportDocument,
  onInstallDocument,
  onResetSaveStatus,
  onNotify,
  onTogglePanel,
  onPersistForSearch,
  onImportDocument,
  onOpenSettings,
}: WorkspaceTopbarProps) {
  return (
    <header className="cw-topbar">
      <div className="cw-project-heading">
        <button type="button" className="cw-home" onClick={onHome}
          disabled={!ready || switching || projectRenaming}
          title={t("home.title")} aria-label={t("home.title")}>
          <img className="cw-brand" src={openDirectorLogoAnimation} alt="OpenDirector" draggable={false} />
          <span>{t("home.title")}</span>
        </button>
        <ProjectSelector
          currentId={docId}
          editNameForId={editProjectNameId}
          readOnly={readOnly}
          name={projectDisplayName(t, docTitle, docDefaultNameIndex)}
          disabled={!ready || switching || projectRenaming}
          onSelect={(project) =>
            onSelectProject(() => openWorkspaceProject(project))
          }
          onCreate={onCreateProject}
          onExamples={onOpenExamples}
          onRename={onRenameCurrent}
          onRenameProject={onRenameProject}
          onDeleteProject={onDeleteProject}
        />
        <div
          className="cw-language-toggle"
          hidden={workspaceMode === "agent"}
          role="group"
          aria-label={t("common.language")}
        >
          <button
            type="button"
            className={locale === "zh-CN" ? "is-active" : ""}
            aria-pressed={locale === "zh-CN"}
            onClick={() => setLocale("zh-CN")}
          >
            {t("common.chinese")}
          </button>
          <span aria-hidden="true">|</span>
          <button
            type="button"
            className={locale === "en-US" ? "is-active" : ""}
            aria-pressed={locale === "en-US"}
            onClick={() => setLocale("en-US")}
          >
            {t("common.englishShort")}
          </button>
        </div>
        {workspaceMode === "canvas" && <NodeInfoButton nodes={docNodes} />}
        {editingState?.mode === "preview" ? (
          <>
            <span className="cw-save-status" role="status">
              {t("canvas.workspace.preview.mode")}
            </span>
            <button
              type="button"
              className="cw-edit-request"
              disabled={editSession.working && !editSession.cancel}
              onClick={editSession.cancel ?? editSession.request}
            >
              {t(editSession.cancel ? "common.cancel" : "canvas.workspace.preview.request")}
            </button>
            {editSession.working && (
              <span
                className="cw-handoff-status"
                role="status"
                title={t("canvas.workspace.handoff.preparing")}
              >
                <span>{t("canvas.workspace.handoff.preparing")}</span>
              </span>
            )}
            {editSession.error && <span className="cw-handoff-error" role="alert">{editSession.error}</span>}
          </>
        ) : editSession.handoffBusy ? (
          <span className="cw-handoff-status" role="status">
            <span>{t("canvas.workspace.handoff.preparing")}</span>
          </span>
        ) : (
          <span className="cw-save-status" title={saveStatusText}>
            <i className={saveStatus.state === "saved" ? "saved" : ""} />
            {desktop && desktopSidebarOpen
              ? saveStatusText
              : switchingStatus || saveStatusText}
          </span>
        )}
        {collabSource && (
          <span className="cw-collaboration" role="status">
            {collabSource === "agent"
              ? t("canvas.workspace.collab.agent")
              : t("canvas.workspace.collab.external")}
          </span>
        )}
        {saveStatus.state === "failed" && (
          <div className="cw-save-conflict-actions">
            <button onClick={onExportDocument}>
              {t("canvas.workspace.save.exportCopy")}
            </button>
            <button
              onClick={() => {
                if (!window.confirm(t("canvas.workspace.save.reloadConfirm")))
                  return;
                void workspaceProjection(docId)
                  .open()
                  .then((next) => {
                    onInstallDocument(next);
                    onResetSaveStatus();
                  })
                  .catch((error) => onNotify(errorMessage(error)));
              }}
            >
              {t("canvas.workspace.save.reload")}
            </button>
          </div>
        )}
      </div>
      <div className="cw-top-actions">
        <div
          className="cw-canvas-top-actions"
          hidden={workspaceMode === "agent"}
        >
          <span ref={assetListAnchor} className="cw-asset-list-anchor">
            <IconButton
              name="search"
              label={t("canvas.workspace.toolbar.assets")}
              tooltipSide="bottom"
              active={panel === "search"}
              onClick={() => {
                if (readOnly) {
                  onTogglePanel("search");
                  return;
                }
                void onPersistForSearch().then((saved) => {
                  if (saved) onTogglePanel("search");
                });
              }}
            />
          </span>
          <IconButton
            name="history"
            label={t("canvas.workspace.toolbar.history")}
            tooltipSide="bottom"
            active={panel === "history"}
            onClick={() => onTogglePanel("history")}
          />
          <IconButton
            disabled={readOnly}
            name="canvasImport"
            label={t("canvas.workspace.toolbar.importCanvas")}
            tooltipSide="bottom"
            size={20}
            onClick={() => importInput.current?.click()}
          />
          <IconButton
            name="canvasExport"
            label={t("canvas.workspace.toolbar.exportCanvas")}
            tooltipSide="bottom"
            size={20}
            onClick={onExportDocument}
          />
          <input
            ref={importInput}
            type="file"
            accept=".canvas,application/zip"
            hidden
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) onImportDocument(file);
            }}
          />
        </div>
        {workspaceMode === "agent" && !assistantMobile && (
          <button
            type="button"
            className="cw-float-on-canvas"
            data-testid="workspace-float-chat"
            onPointerDown={preserveModeInput}
            onClick={async () => {
              if (!(await onRequestCanvasEntry())) return;
              onEnableFloatingAssistant();
              onSetAssistantOpen(true);
              onChangeWorkspaceMode("canvas");
              requestAnimationFrame(() =>
                focusAfterModeChange(
                  root.current?.querySelector<HTMLElement>(
                    ".cw-assistant-move-handle",
                  ),
                ),
              );
            }}
          >
            <CanvasIcon name="floatPanel" size={16} />
            {t("workspaceModes.floatOnCanvas")}
          </button>
        )}
        {workspaceMode === "agent" && (
          <IconButton
            name="settings"
            label={t("canvas.workspace.toolbar.settings")}
            onClick={onOpenSettings}
          />
        )}
        <UpdateIndicator />
        {desktop && window.opendirectorDesktop?.showMore && (
          <IconButton
            name="more"
            label={t("common.more")}
            tooltipSide="bottom"
            onClick={() => window.opendirectorDesktop?.showMore?.()}
          />
        )}
        {!editing && modeSwitch}
      </div>
    </header>
  );
}
