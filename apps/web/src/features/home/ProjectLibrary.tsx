import { useMemo, useRef } from "react";
import type { UnreadableWorkspaceProject, WorkspaceProject } from "../../backend/workspace";
import { useI18n } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { sortedProjectNames } from "../canvas/projectDisplayName";
import { ProjectCard, projectPage } from "./ProjectCard";
import { matchesProjectLabel, projectLabels } from "../canvas/projectLabels";

export type LibraryView = {
  query: string;
  list: boolean;
  descending: boolean;
  limit: number;
};

const pageSize = 48;
export const initialLibraryView: LibraryView = { query: "", list: false, descending: false, limit: pageSize };

interface Props {
  projects: WorkspaceProject[];
  unreadable: UnreadableWorkspaceProject[];
  lastId?: string;
  renamedId?: string;
  openingId?: string;
  loading: boolean;
  busy: boolean;
  error?: string;
  view: LibraryView;
  onViewChange: (next: LibraryView) => void;
  onOpen: (id: string) => void;
  onBlank: () => void;
  onRename: (project: WorkspaceProject) => void;
}

export function ProjectSearch({ query, onChange, input, label }: {
  query: string;
  onChange: (text: string) => void;
  input: React.RefObject<HTMLInputElement | null>;
  label?: string;
}) {
  const { t } = useI18n();
  return (
    <div className="od-library-search">
      <CanvasIcon name="search" size={16} />
      <input type="search" ref={input} value={query} onChange={event => onChange(event.target.value)}
        onKeyDown={event => {
          if (event.key === "Escape" && query && !event.nativeEvent.isComposing) {
            event.preventDefault();
            onChange("");
          }
        }}
        aria-label={label ?? t("canvas.project.search")} placeholder={label ?? t("canvas.project.search")} />
      {query && (
        <button type="button" aria-label={t("canvas.project.clearSearch")} title={t("canvas.project.clearSearch")}
          onClick={() => { onChange(""); input.current?.focus(); }}>
          <CanvasIcon name="close" size={16} />
        </button>
      )}
    </div>
  );
}

export function ProjectLibrary({
  projects, unreadable, lastId, renamedId, openingId, loading, busy, error, view, onViewChange, onOpen, onBlank, onRename,
}: Props) {
  const { locale, t } = useI18n();
  const search = useRef<HTMLInputElement>(null);
  const { query, list, descending, limit } = view;
  const ordered = useMemo(() => sortedProjectNames(t, projects, locale, "", descending),
    [projects, descending, locale, t]);
  const labels = useMemo(() => projectLabels(ordered), [ordered]);
  const matches = useMemo(() => query ? ordered.filter(({ project, displayName }) =>
    matchesProjectLabel(displayName, labels.get(project.id), query)) : ordered, [ordered, labels, query]);

  const cards = projectPage(matches, limit, renamedId);

  function filter(text: string) {
    onViewChange({ ...view, query: text, limit: pageSize });
  }

  function clearSearch() {
    filter("");
    search.current?.focus();
  }

  return (
    <div className="od-library">
      <header>
        <h1>{t("canvas.project.caption")}</h1>
        {projects.length > 0 && (
          <ProjectSearch query={query} onChange={filter} input={search} />
        )}
        <button className="od-home-create" disabled={busy} onClick={onBlank}>
          <CanvasIcon name="plus" size={16} />{t("home.newCanvas")}
        </button>
      </header>
      {loading && <div role="status">{t("canvas.project.loading")}</div>}
      {unreadable.length > 0 && (
        <details>
          <summary>{t("home.unreadable", { count: unreadable.length })}</summary>
          {unreadable.map(item => <div key={item.path}>{item.name}</div>)}
        </details>
      )}
      {projects.length > 0 ? (
        <>
          <div className="od-library-tools">
            <span aria-live="polite">
              {query.trim() ? t("home.searchResults", { count: matches.length, total: projects.length })
                : <>{t("home.allProjects")} · {projects.length}</>}
            </span>
            <button onClick={() => onViewChange({ ...view, descending: !descending })}>
              {t(descending ? "home.descending" : "home.ascending")}
              <CanvasIcon name={descending ? "arrowDown" : "arrowUp"} size={15} />
            </button>
            <div>
              <button aria-label={t("home.grid")} title={t("home.grid")} aria-pressed={!list}
                onClick={() => onViewChange({ ...view, list: false })}>
                <CanvasIcon name="grid" size={17} />
              </button>
              <button aria-label={t("home.list")} title={t("home.list")} aria-pressed={list}
                onClick={() => onViewChange({ ...view, list: true })}>
                <CanvasIcon name="list" size={17} />
              </button>
            </div>
          </div>
          {!matches.length && !loading && !error && (
            <div className="od-library-empty">
              <CanvasIcon name="search" size={24} />
              {t("canvas.project.noSearchResults")}
              <button type="button" onClick={clearSearch}>{t("home.showAllProjects")}</button>
            </div>
          )}
          <div className={list ? "od-library-list" : "od-home-projects"}>
            {cards.map(({ project }) => (
              <ProjectCard key={project.id} project={project} label={labels.get(project.id)}
                last={lastId === project.id} disabled={busy}
                openingId={openingId} canRename={!loading} onOpen={onOpen} onRename={onRename} />
            ))}
          </div>
          {matches.length > cards.length && <button className="od-home-more"
            onClick={() => onViewChange({ ...view, limit: limit + pageSize })}>
            {t("common.more")}<CanvasIcon name="chevronDown" size={14} />
          </button>}
        </>
      ) : !loading && !error && !unreadable.length && <p>{t("home.noProjects")}</p>}
    </div>
  );
}
