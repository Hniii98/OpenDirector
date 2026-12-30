import type { WorkspaceProject } from "../../backend/workspace";
import { useT } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { withProjectLabel } from "../canvas/projectLabels";
import { projectDisplayName } from "../canvas/projectDisplayName";
import "./ProjectLibrary.css";

export function projectPage<T extends { project: WorkspaceProject }>(items: T[], limit: number, renamedId?: string) {
  const page = items.slice(0, limit);
  if (renamedId && page.length < items.length && !page.some(item => item.project.id === renamedId)) {
    const renamed = items.find(item => item.project.id === renamedId);
    if (renamed) page.push(renamed);
  }
  return page;
}

interface Props {
  project: WorkspaceProject;
  openingId?: string;
  last: boolean;
  disabled: boolean;
  canRename: boolean;
  onOpen: (id: string) => void;
  onRename: (project: WorkspaceProject) => void;
  canvas?: boolean;
  label?: string;
}

export function ProjectCard({ project, openingId, last, disabled, canRename, onOpen, onRename, canvas, label }: Props) {
  const t = useT();
  const title = projectDisplayName(t, project.name, project.defaultNameIndex);
  const opening = openingId === project.id;
  const status = opening ? t("home.projectOpening") : last ? t("home.last") : undefined;
  const fullTitle = withProjectLabel(title, label);
  const rename = t("home.rename", { name: fullTitle });
  return (
    <div className="od-home-project od-library-item" data-project-id={project.id} data-last={last}>
      <button type="button" className="od-library-open" title={fullTitle} disabled={disabled}
        aria-busy={opening || undefined} aria-description={last && !opening ? undefined : status}
        onClick={() => onOpen(project.id)}>
        <i className="od-library-icon" aria-hidden="true">
          {opening ? <i className="canvas-loading-spinner" /> : <>
            <CanvasIcon name={canvas ? "canvas" : "timeline"} size={20} />
            <CanvasIcon name="arrowRight" size={18} />
          </>}
        </i>
        <span>{title}{label && <bdi className="od-project-label">{label}</bdi>}</span>
        {status && <small aria-hidden={!last || opening}>{status}</small>}
      </button>
      <button type="button" className="od-library-rename" title={rename} disabled={disabled || !canRename}
        aria-label={rename} onClick={() => onRename(project)}>
        <CanvasIcon name="pencil" size={16} />
      </button>
    </div>
  );
}
