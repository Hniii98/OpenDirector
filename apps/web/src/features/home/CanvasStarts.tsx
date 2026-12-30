import type { WorkspaceProject } from "../../backend/workspace";
import { useT } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { withProjectLabel } from "../canvas/projectLabels";
import { projectDisplayName } from "../canvas/projectDisplayName";
import { CanvasCover } from "./CanvasCover";
import "./CanvasStarts.css";

interface Props {
  projects: WorkspaceProject[];
  lastId?: string;
  openingId?: string;
  busy: boolean;
  loading: boolean;
  labels: ReadonlyMap<string, string>;
  onBlank: () => void;
  onOpen: (id: string) => void;
  onAll: () => void;
}

export function CanvasStarts({ projects, lastId, openingId, busy, loading, labels, onBlank, onOpen, onAll }: Props) {
  const t = useT();
  return (
    <div className="od-canvas-starts" role="group" aria-label={t("home.canvas")}>
      <div className="od-canvas-starts-heading">
        {t("home.openCanvas")}
        <button type="button" className="od-canvas-starts-all" onClick={onAll} disabled={busy}>
          {t("home.allCanvases")}<CanvasIcon name="chevronRight" size={14} />
        </button>
      </div>
      <div className="od-canvas-starts-grid" aria-busy={loading}>
        <button type="button" className="od-canvas-start-blank" disabled={busy} onClick={onBlank}>
          <CanvasIcon name="plus" size={26} />{t("home.newCanvas")}
        </button>
        {projects.map(({ id, name, defaultNameIndex }) => {
          const title = projectDisplayName(t, name, defaultNameIndex);
          const label = labels.get(id);
          const opening = openingId === id;
          const state = opening ? t("home.projectOpening") : lastId === id ? t("home.last") : undefined;
          return (
            <button key={id} type="button" className="od-canvas-start-project" data-project-id={id}
              disabled={busy} aria-busy={opening} title={withProjectLabel(title, label)}
              onClick={() => onOpen(id)}>
              <span className="od-canvas-art" aria-hidden="true">
                <CanvasCover projectId={id} />
                <svg viewBox="0 0 32 28" width="32" height="28" fill="none">
                  <path d="M6 2v24m17-24v10M2 6h25M2 22h13" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" />
                  <path d="M23 14c1.2 4.1 2.7 5.6 7 7-4.3 1.3-5.8 2.8-7 7-1.3-4.2-2.8-5.7-7-7 4.2-1.4 5.7-2.9 7-7Z" fill="currentColor" />
                </svg>
              </span>
              {state && <small>{opening && <i className="canvas-loading-spinner" />}{state}</small>}
              <span className="od-canvas-start-title">{title}</span>
              {label && <bdi className="od-canvas-start-label">{label}</bdi>}
              <CanvasIcon name="arrowUpRight" size={16} />
            </button>
          );
        })}
      </div>
    </div>
  );
}
