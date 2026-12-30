import { useEffect, useMemo, useRef, useState } from "react";
import logo from "../../assets/open_director_logo.png";
import { ProjectCard, projectPage } from "./ProjectCard";
import { initialLibraryView, ProjectLibrary, ProjectSearch } from "./ProjectLibrary";
import type { UnreadableWorkspaceProject, WorkspaceProject } from "../../backend/workspace";
import { useI18n } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { ProjectNameDialog } from "../canvas/ProjectNameDialog";
import coffee from "./coffee.webp";
import story from "./story.webp";
import travel from "./travel.webp";
import { CanvasStarts } from "./CanvasStarts";
import { matchesProjectLabel, projectLabels, queryAfterRename, withProjectLabel } from "../canvas/projectLabels";
import { projectDisplayName, sortedProjectNames } from "../canvas/projectDisplayName";
import "./HomePage.css";

interface HomePageProps {
  projects: WorkspaceProject[];
  unreadable: UnreadableWorkspaceProject[];
  onRename: (project: WorkspaceProject, name: string) => Promise<void>;
  lastId?: string;
  loading: boolean;
  error?: string;
  busy: boolean;
  idea: string;
  onIdeaChange: (value: string) => void;
  initialCanvas: boolean;
  openingId?: string;
  onCreate: (mode: "idea" | "text") => void;
  onBlank: () => void;
  onOpen: (id: string, canvas: boolean) => void;
  canRetry: boolean;
  onRetry: () => void;
  onStartNew?: () => void;
}

const examples = [
  { label: "home.ad", idea: "home.adIdea", image: coffee },
  { label: "home.travel", idea: "home.travelIdea", image: travel },
  { label: "home.story", idea: "home.storyIdea", image: story },
] as const;

function HomeIcon() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.75" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 10 12 3l9 7v11h-6v-7H9v7H3Z" />
    </svg>
  );
}

const pageSize = 12;

export default function HomePage({
  projects, unreadable, onRename, lastId, loading, error, busy, idea, initialCanvas,
  onIdeaChange, onCreate, openingId, onBlank, onOpen, canRetry, onRetry, onStartNew,
}: HomePageProps) {
  const { locale, setLocale, t } = useI18n();
  const input = useRef<HTMLTextAreaElement>(null);
  const [library, setLibrary] = useState(initialLibraryView);
  const [target, setTarget] = useState<WorkspaceProject>();
  const [renamedId, setRenamedId] = useState<string>();
  const renameTrigger = useRef<string | null>(null);
  const [limit, setLimit] = useState(pageSize);
  const [page, setPage] = useState<"home" | "canvas" | "projects">("home");
  const workspace = page === "canvas";
  const [canvasQuery, setCanvasQuery] = useState("");
  const search = useRef<HTMLInputElement>(null);
  const failure = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (error && !busy) failure.current?.scrollIntoView({ block: "nearest" });
  }, [error, busy]);
  const [canvas, setCanvas] = useState(() => {
    try { return initialCanvas || (!!idea && sessionStorage.getItem("opendirector.home.canvas") === "1"); }
    catch { return initialCanvas; }
  });
  const hasDraft = !!idea;
  useEffect(() => {
    try {
      if (canvas && hasDraft) sessionStorage.setItem("opendirector.home.canvas", "1");
      else sessionStorage.removeItem("opendirector.home.canvas");
    } catch { return; }
  }, [canvas, hasDraft]);
  const canCreate = !busy && !!idea.trim();
  const create = () => onCreate(canvas ? "text" : "idea");
  const open = (id: string) => onOpen(id, workspace);
  const ordered = useMemo(() => {
    const items = sortedProjectNames(t, projects, locale);
    const last = items.findIndex(item => item.project.id === lastId);
    if (last > 0) items.unshift(...items.splice(last, 1));
    return items;
  }, [projects, lastId, locale, t]);

  const labels = useMemo(() => projectLabels(ordered), [ordered]);
  const canvases = useMemo(() => ordered.slice(0, 3).map(item => item.project), [ordered]);
  const visible = workspace && canvasQuery ? ordered.filter(({ project, displayName }) =>
    matchesProjectLabel(displayName, labels.get(project.id), canvasQuery)) : ordered;
  const hasLastProject = !!lastId && ordered[0]?.project.id === lastId;
  const cards = projectPage(visible, limit, renamedId);

  function startRename(project: WorkspaceProject) {
    renameTrigger.current = project.id;
    setTarget(project);
  }

  useEffect(() => {
    if (target || loading || !renameTrigger.current) return;
    const id = renameTrigger.current;
    renameTrigger.current = null;
    if (document.activeElement !== document.body) return;
    document.querySelector<HTMLButtonElement>(
      `.od-library-item[data-project-id="${CSS.escape(id)}"] .od-library-rename:enabled`,
    )?.focus();
  }, [target, loading]);

  async function rename(project: WorkspaceProject, name: string) {
    if (name === projectDisplayName(t, project.name, project.defaultNameIndex)) return;
    await onRename(project, name);
    setRenamedId(project.id);
    if (page === "home") return;
    const current = workspace ? canvasQuery : library.query;
    const query = queryAfterRename(ordered, project.id, name, current);
    if (query === current) return;
    if (workspace) setCanvasQuery(query);
    else setLibrary({ ...library, query, limit: initialLibraryView.limit });
  }

  function fillExample(text: string) {
    onIdeaChange(idea ? idea + "\n" + text : text);
    input.current?.focus();
    input.current?.scrollIntoView({ block: "center" });
  }

  function navigate(next: typeof page) {
    if (next !== page) {
      setLimit(pageSize);
      setRenamedId(undefined);
    }
    setPage(next);
    if (next === "home") requestAnimationFrame(() => input.current?.focus());
  }

  function showAllProjects() {
    setLibrary({ ...library, query: "", limit: initialLibraryView.limit });
    navigate("projects");
  }

  const navigation = <>
    <button aria-current={page === "home" ? "page" : undefined} onClick={() => navigate("home")}>
      <HomeIcon />{t("home.title")}
    </button>
    <button className="od-home-canvases" aria-current={workspace ? "page" : undefined}
      onClick={() => navigate("canvas")}>
      <CanvasIcon name="canvas" size={17} />{t("home.canvas")}
    </button>
    <button className="od-project-tab" aria-current={page === "projects" ? "page" : undefined}
      onClick={() => navigate("projects")}>
      <CanvasIcon name="folder" size={17} />{t("canvas.project.caption")}
    </button>
  </>;

  return (
    <div className="od-home">
      <header className="od-home-bar">
        {navigation}
        <button className="od-home-blank" aria-label={t("home.blank")} title={t("home.blank")} disabled={busy} onClick={onBlank}>
          <CanvasIcon name="plus" size={16} />{t("home.blank")}
        </button>
        <div className="od-home-language" role="group" aria-label={t("common.language")}>
          <button aria-pressed={locale === "zh-CN"} onClick={() => setLocale("zh-CN")}>{t("common.chinese")}</button>
          <button aria-pressed={locale === "en-US"} onClick={() => setLocale("en-US")}>{t("common.englishShort")}</button>
        </div>
      </header>

      <aside className="od-home-side">
        <div className="od-home-brand"><img src={logo} alt="" />{t("home.brand")}</div>
        {navigation}
        {ordered.length > 0 && <h2>{t("home.shortcuts")}</h2>}
        <nav aria-label={t("canvas.project.menuLabel")}>
          {ordered.slice(0, 6).map(({ project: { id }, displayName: title }) => (
            <button key={id} disabled={busy} title={withProjectLabel(title, labels.get(id))} onClick={() => open(id)}>
              <CanvasIcon name={id === lastId ? "clock" : "timeline"} /><span>{title}</span>{labels.has(id) && <bdi className="od-project-label">{labels.get(id)}</bdi>}
            </button>
          ))}
        </nav>
      </aside>

      <main key={page} className={page === "home" ? undefined : "od-canvas-library"}>
        {page === "projects" ? null : workspace ? (
          <>
            <div className="od-canvases-header">
              <h1>{t("home.canvas")}</h1>
              {projects.length > 0 && <ProjectSearch input={search} label={t("home.searchCanvas")}
                query={canvasQuery} onChange={text => { setCanvasQuery(text); setLimit(pageSize); }} />}
            </div>
            <button className="od-canvas-new" disabled={busy} onClick={onBlank}>
              <CanvasIcon name="plus" size={24} />{t("home.newCanvas")}
            </button>
          </>
        ) : (
          <>
            <h1>{t(canvas ? "home.canvasHeading" : "home.heading")}</h1>
            <div className="od-home-modes" role="group" aria-label={t("home.mode")}
              onKeyDown={event => {
                if (busy || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
                event.preventDefault();
                const next = event.key === "ArrowRight";
                setCanvas(next);
                event.currentTarget.querySelectorAll("button")[next ? 1 : 0].focus();
              }}>
              <button aria-pressed={!canvas} onClick={() => setCanvas(false)} disabled={busy}>
                <CanvasIcon name="sparkle" size={16} />{t("home.generate")}
              </button>
              <button aria-pressed={canvas} onClick={() => setCanvas(true)} disabled={busy}>
                <CanvasIcon name="canvas" size={16} />{t("home.canvas")}
              </button>
            </div>
            {canvas && <CanvasStarts projects={canvases} lastId={lastId} labels={labels}
              openingId={openingId} busy={busy} loading={loading} onBlank={onBlank}
              onOpen={id => onOpen(id, true)} onAll={() => { setCanvasQuery(""); navigate("canvas"); }} />}
            {canvas && <div className="od-canvas-script-title">{t("home.canvasFromScript")}</div>}
            <div className="od-home-composer" data-canvas={canvas}>
              <textarea
                ref={input}
                value={idea}
                readOnly={busy}
                aria-label={t("home.idea")}
                aria-describedby="od-home-hint"
                placeholder={t(canvas ? "home.canvasPlaceholder" : "home.placeholder")}
                onChange={event => onIdeaChange(event.target.value)}
                onKeyDown={event => {
                  if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.nativeEvent.isComposing) {
                    event.preventDefault();
                    if (canCreate && !event.repeat) create();
                  }
                }}
              />
              <div>
                <span id="od-home-hint">
                  <CanvasIcon name={canvas ? "text" : "chatBubble"} size={16} />
                  {t(canvas ? "home.canvasHint" : "home.hint")}
                </span>
                <button className="od-home-create" disabled={!canCreate} onClick={create}>
                  {t(canvas ? "home.carry" : "home.create")}
                  <CanvasIcon name="arrowRight" />
                </button>
              </div>
            </div>
          </>
        )}
        {busy && <div className="od-home-progress" role="status"><span className="canvas-loading-spinner" />{t("app.loading")}</div>}
        {error && (
          <div role="alert" ref={failure}>
            <span>{error}</span>
            <button disabled={busy || !canRetry} onClick={onRetry}>{t("common.retry")}</button>
            {onStartNew && <button disabled={busy} onClick={onStartNew}>{t("home.startNew")}</button>}
          </div>
        )}

        {page === "home" && (
          <section>
            <h2>{t("home.examples")}<small>{t(idea ? "home.append" : "home.fill")}</small></h2>
            <div className="od-home-examples">
              {examples.map(example => (
                <button className="od-home-example" key={example.label} disabled={busy}
                  onClick={() => fillExample(t(example.idea))}>
                  <img src={example.image} alt="" />
                  <span>{t(example.label)}</span>
                  <CanvasIcon name="arrowUpRight" />
                </button>
              ))}
            </div>
          </section>
        )}

        {page === "projects" ? (
          <ProjectLibrary openingId={openingId} projects={projects} unreadable={unreadable} lastId={lastId} renamedId={renamedId}
            busy={busy} loading={loading} error={error} onRename={startRename}
            view={library} onViewChange={setLibrary}
            onBlank={onBlank} onOpen={open} />
        ) : page === "home" && canvas ? null : <section>
          <h2>
            {t(workspace || hasLastProject ? "home.continue" : "canvas.project.caption")}
            <button className="od-all-projects" onClick={showAllProjects}>
              {t("home.allProjects")}<CanvasIcon name="chevronRight" size={14} />
            </button>
          </h2>
          {loading && <div role="status">{t("canvas.project.loading")}</div>}
          {!loading && !error && !ordered.length && <p>{t(workspace ? "home.noCanvas" : "home.empty")}</p>}
          {workspace && ordered.length > 0 && !visible.length && !loading && !error &&
            <div className="od-library-empty" role="status">{t("canvas.project.noSearchResults")}</div>}
          <div className="od-home-projects">
            {cards.map(({ project }) => (
              <ProjectCard openingId={openingId} key={project.id} project={project} label={labels.get(project.id)} last={project.id === lastId}
                disabled={busy} canRename={!loading} canvas={workspace}
                onOpen={open} onRename={startRename} />
            ))}
          </div>
          {visible.length > cards.length && (
            <button className="od-home-more" onClick={() => setLimit(limit + pageSize)}>
              {t("common.more")}<CanvasIcon name="chevronDown" size={14} />
            </button>
          )}
        </section>}
      </main>
      {target && <ProjectNameDialog
        initialName={projectDisplayName(t, target.name, target.defaultNameIndex)}
        title={withProjectLabel(t("canvas.project.renameTitle"), labels.get(target.id))}
        submitLabel={t("canvas.project.saveName")}
        hint={t("canvas.project.renameHint")}
        onClose={() => setTarget(undefined)}
        onSubmit={name => rename(target, name)}
      />}
    </div>
  );
}
