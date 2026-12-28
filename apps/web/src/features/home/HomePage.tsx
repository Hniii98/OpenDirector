import { useMemo, useRef, useState } from "react";
import logo from "../../assets/open_director_logo.png";
import { ProjectLibrary } from "./ProjectLibrary";
import type { UnreadableWorkspaceProject, WorkspaceProject } from "../../backend/workspace";
import { useI18n } from "../../i18n/I18nProvider";
import { CanvasIcon } from "../canvas/CanvasIcon";
import { projectDisplayName } from "../canvas/projectDisplayName";
import coffee from "./coffee.webp";
import story from "./story.webp";
import travel from "./travel.webp";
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
  onIdeaChange, onCreate, onBlank, onOpen, canRetry, onRetry, onStartNew,
}: HomePageProps) {
  const { locale, setLocale, t } = useI18n();
  const input = useRef<HTMLTextAreaElement>(null);
  const [limit, setLimit] = useState(pageSize);
  const [page, setPage] = useState<"home" | "canvas" | "projects">("home");
  const workspace = page === "canvas";
  const [canvas, setCanvas] = useState(initialCanvas);
  const hasText = !!idea.trim();
  const canCreate = !busy && (canvas || hasText);
  const create = () => hasText ? onCreate(canvas ? "text" : "idea") : onBlank();
  const open = (id: string) => onOpen(id, workspace);
  const ordered = useMemo(() => {
    const last = projects.find(project => project.id === lastId);
    const items = last ? [last, ...projects.filter(project => project.id !== lastId)] : projects;
    return items.map(({ id, name, defaultNameIndex }) => ({
      id, title: projectDisplayName(t, name, defaultNameIndex),
    }));
  }, [projects, lastId, t]);

  function fillExample(text: string) {
    onIdeaChange(idea ? idea + "\n" + text : text);
    input.current?.focus();
    input.current?.scrollIntoView({ block: "center" });
  }

  function navigate(next: typeof page) {
    setPage(next);
    setLimit(pageSize);
    if (next === "home") input.current?.focus();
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
          {ordered.slice(0, 6).map(({ id, title }) => (
            <button key={id} disabled={busy} title={title} onClick={() => open(id)}>
              <CanvasIcon name="timeline" /><span>{title}</span>
            </button>
          ))}
        </nav>
      </aside>

      <main key={page} className={page === "home" ? undefined : "od-canvas-library"}>
        {page === "projects" ? null : workspace ? (
          <>
            <h1>{t("home.canvas")}</h1>
            <button className="od-canvas-new" disabled={busy} onClick={onBlank}>
              <CanvasIcon name="plus" size={24} />{t("home.newCanvas")}
            </button>
          </>
        ) : (
          <>
            <h1>{t("home.heading")}</h1>
            <div className="od-home-modes" role="group" aria-label={t("home.mode")}>
              <button aria-pressed={!canvas} onClick={() => setCanvas(false)} disabled={busy}>
                <CanvasIcon name="sparkle" size={16} />{t("home.generate")}
              </button>
              <button aria-pressed={canvas} onClick={() => setCanvas(true)} disabled={busy}>
                <CanvasIcon name="canvas" size={16} />{t("home.canvas")}
              </button>
            </div>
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
                  {t(canvas ? hasText ? "home.carry" : "home.newCanvas" : "home.create")}
                  <CanvasIcon name="arrowRight" />
                </button>
              </div>
            </div>
          </>
        )}
        {busy && <div role="status"><span className="canvas-loading-spinner" />{t("app.loading")}</div>}
        {error && (
          <div role="alert">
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
          <ProjectLibrary projects={projects} unreadable={unreadable} lastId={lastId}
            busy={busy} loading={loading} error={error} onRename={onRename}
            onBlank={onBlank} onOpen={open} />
        ) : <section>
          <h2>
            {t(workspace ? "home.continue" : "canvas.project.caption")}
            <button className="od-all-projects" onClick={() => navigate("projects")}>
              {t("home.allProjects")}<CanvasIcon name="chevronRight" size={14} />
            </button>
          </h2>
          {loading && <div role="status">{t("canvas.project.loading")}</div>}
          {!loading && !error && !ordered.length && <p>{t(workspace ? "home.noCanvas" : "home.empty")}</p>}
          <div className="od-home-projects">
            {ordered.slice(0, limit).map(({ id, title }) => (
              <button key={id} className="od-home-project" data-project-id={id}
                disabled={busy} title={title} onClick={() => open(id)}>
                <CanvasIcon name={workspace ? "canvas" : "timeline"} size={22} />
                {id === lastId && <small><CanvasIcon name="clock" size={14} />{t("home.last")}</small>}
                <span>{title}</span>
              </button>
            ))}
          </div>
          {ordered.length > limit && (
            <button className="od-home-more" onClick={() => setLimit(limit + pageSize)}>
              {t("common.more")}<CanvasIcon name="chevronDown" size={14} />
            </button>
          )}
        </section>}
      </main>
    </div>
  );
}
