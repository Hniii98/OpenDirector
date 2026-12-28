import { useMemo, useRef, useState } from "react";
import type { UnreadableWorkspaceProject, WorkspaceProject } from "../../backend/workspace";
import { useI18n } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { ProjectNameDialog } from "../canvas/ProjectNameDialog";
import { filterProjectNames, projectDisplayName } from "../canvas/projectDisplayName";

interface Props {
  projects: WorkspaceProject[];
  unreadable: UnreadableWorkspaceProject[];
  lastId?: string;
  loading: boolean;
  busy: boolean;
  error?: string;
  onOpen: (id: string) => void;
  onBlank: () => void;
  onRename: (project: WorkspaceProject, name: string) => Promise<void>;
}

const pageSize = 48;

export function ProjectLibrary({
  projects, unreadable, lastId, loading, busy, error, onOpen, onBlank, onRename,
}: Props) {
  const { locale, t } = useI18n();
  const search = useRef<HTMLInputElement>(null);
  const [query, setQuery] = useState("");
  const [list, setList] = useState(false);
  const [descending, setDescending] = useState(false);
  const [limit, setLimit] = useState(pageSize);
  const [target, setTarget] = useState<WorkspaceProject>();
  const matches = useMemo(() => {
    const order = new Intl.Collator(locale, { numeric: true });
    return filterProjectNames(t, projects, query).sort((a, b) =>
      order.compare(a.displayName, b.displayName) * (descending ? -1 : 1));
  }, [projects, query, descending, locale, t]);

  function filter(text: string) {
    setQuery(text);
    setLimit(pageSize);
  }

  return (
    <div className="od-library">
      <header>
        <h1>{t("canvas.project.caption")}</h1>
        <label>
          <CanvasIcon name="search" size={16} />
          <input type="search" ref={search} value={query} onChange={event => filter(event.target.value)}
            aria-label={t("canvas.project.search")} placeholder={t("canvas.project.search")} />
        </label>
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
            <span aria-live="polite">{t("home.allProjects")} · {matches.length}</span>
            <button onClick={() => setDescending(!descending)}>
              {t(descending ? "home.descending" : "home.ascending")}
              <CanvasIcon name={descending ? "arrowDown" : "arrowUp"} size={15} />
            </button>
            <div>
              <button aria-label={t("home.grid")} title={t("home.grid")} aria-pressed={!list} onClick={() => setList(false)}>
                <CanvasIcon name="grid" size={17} />
              </button>
              <button aria-label={t("home.list")} title={t("home.list")} aria-pressed={list} onClick={() => setList(true)}>
                <CanvasIcon name="list" size={17} />
              </button>
            </div>
          </div>
          {!matches.length && <div className="od-library-empty">
            {t("canvas.project.noSearchResults")}
            <button onClick={() => { filter(""); search.current?.focus(); }}>{t("canvas.project.clearSearch")}</button>
          </div>}
          <div className={list ? "od-library-list" : "od-home-projects"}>
            {matches.slice(0, limit).map(({ project, displayName }) => (
              <div key={project.id} className="od-library-item" data-project-id={project.id}>
                <button disabled={busy} title={displayName} onClick={() => onOpen(project.id)}>
                  <CanvasIcon name="timeline" size={list ? 19 : 23} />
                  <span>{displayName}</span>
                  {lastId === project.id && <small><CanvasIcon name="clock" size={14} />{t("home.last")}</small>}
                </button>
                <button className="od-library-rename" title={t("common.rename")} disabled={busy || loading}
                  aria-label={t("home.rename", { name: displayName })} onClick={() => setTarget(project)}>
                  <CanvasIcon name="pencil" size={16} />
                </button>
              </div>
            ))}
          </div>
          {matches.length > limit && <button className="od-home-more" onClick={() => setLimit(limit + pageSize)}>
            {t("common.more")}<CanvasIcon name="chevronDown" size={14} />
          </button>}
        </>
      ) : !loading && !error && !unreadable.length && <p>{t("home.noProjects")}</p>}
      {target && <ProjectNameDialog
        initialName={projectDisplayName(t, target.name, target.defaultNameIndex)}
        title={t("canvas.project.renameTitle")}
        submitLabel={t("canvas.project.saveName")}
        hint={t("canvas.project.renameHint")}
        onClose={() => setTarget(undefined)}
        onSubmit={async name => {
          if (name === projectDisplayName(t, target.name, target.defaultNameIndex)) return;
          await onRename(target, name);
          if (query.trim()) filter(name);
        }}
      />}
    </div>
  );
}
