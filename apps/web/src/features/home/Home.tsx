import { useEffect, useRef, useState } from "react";
import { errorMessage } from "../../backend/api";
import { conversation, conversationIsEmpty, saveChatDraft } from "../../backend/chat";
import { draftOf } from "../../backend/chatDrafts";
import { getEditingState } from "../../backend/editSession";
import { releaseBackendProject } from "../../backend/projects";
import {
  createWorkspaceProject, lastWorkspaceProjectId, listWorkspaceProjects,
  openWorkspaceProject, primeInitialWorkspace, renameWorkspaceProject, workspaceProjection, workspaceProjectPath, type WorkspaceProjectList,
} from "../../backend/workspace";
import { tNow } from "../../i18n/messages";
import { useT, type Translate } from "../../i18n/I18nProvider";
import { projectDisplayName } from "../canvas/projectDisplayName";
import { needsFirstCanvasSetup } from "../providers/ModelSetup";
import HomePage from "./HomePage";

type Creation = "idea" | "blank" | "text";
export type HomeEntry = Creation | "existing" | "resume";
type Action = { kind: HomeEntry; id: string; node?: { id: string; title: string; writeId: string } };

function isCreation(kind: HomeEntry): kind is Creation {
  return kind !== "existing" && kind !== "resume";
}

const draftKey = "opendirector.home.idea.v1";

function defaultName(suffix: number) {
  return suffix === 1 ? tNow("errors.backend.untitled") : tNow("errors.backend.untitledSuffix", { suffix });
}

function pendingCreation(): Action | null {
  const action = window.history.state?.homeCreation;
  if (typeof action?.id !== "string") return null;
  if (action.kind === "idea" || action.kind === "blank") return action;
  if (action.kind === "text" && typeof action.node?.id === "string" &&
      typeof action.node.title === "string" && typeof action.node.writeId === "string") return action;
  return null;
}

function readIdea() {
  try { return sessionStorage.getItem(draftKey) ?? ""; }
  catch { return ""; }
}

async function openFromHome(action: Action, idea: string, t: Translate) {
  const { id, kind } = action;
  if (isCreation(kind)) {
    const { projects, unreadable } = await listWorkspaceProjects({ fresh: true });
    if (!projects.some(p => p.id === id)) {
      const names = new Set([...projects, ...unreadable].map(p => p.name.toLowerCase()));
      const indices = new Set(projects.map(p => p.defaultNameIndex));
      let index = 1;
      while (
        indices.has(index) ||
        names.has(defaultName(index).toLowerCase()) ||
        names.has(projectDisplayName(t, "", index).toLowerCase())
      ) index++;
      await createWorkspaceProject(defaultName(index), id, index);
    }
  }
  let document = await openWorkspaceProject({ id });
  if (kind !== "idea" && kind !== "text") return document;
  try {
    if (kind === "text") {
      const entry = action.node;
      if (!entry || getEditingState(id)?.mode !== "edit") throw new Error(t("home.canvasConflict"));
      document = await workspaceProjection(id).startWithText(entry, idea);
      const node = document.nodes.find(item => item.id === entry.id);
      if (node?.type !== "text" || !node.data.backendAssetId || node.data.text !== idea)
        throw new Error(t("home.canvasConflict"));
      if (!needsFirstCanvasSetup()) return document;
    }
    if (getEditingState(id)?.mode !== "edit") throw new Error(t("home.draftConflict"));
    const { conversation: stored, activeTurnId } = await conversation(id);
    if (activeTurnId) throw new Error(t("home.draftConflict"));
    if (conversationIsEmpty(stored)) {
      await saveChatDraft(id, draftOf({ ...stored, draft: idea, draftContent: [{ type: "text", text: idea }] }));
    } else if (stored.draft !== idea) {
      throw new Error(t("home.draftConflict"));
    }
    return document;
  } catch (error) {
    await releaseBackendProject();
    throw error;
  }
}

export default function Home({ onEnter }: { onEnter: (entry: HomeEntry) => void }) {
  const t = useT();
  const [idea, setIdea] = useState(readIdea);
  const [catalog, setCatalog] = useState<WorkspaceProjectList>();
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState(pendingCreation);
  const [error, setError] = useState("");
  const [catalogError, setCatalogError] = useState("");
  const [reload, setReload] = useState(0);
  const [settledReload, setSettledReload] = useState<number>();
  const running = useRef(false);

  useEffect(() => {
    let cancelled = false;
    setCatalogError("");
    listWorkspaceProjects({ fresh: true }).then(result => {
      if (!cancelled) setCatalog(result);
    }).catch(reason => {
      if (!cancelled) setCatalogError(errorMessage(reason));
    }).finally(() => { if (!cancelled) setSettledReload(reload); });
    return () => { cancelled = true; };
  }, [reload]);

  function changeIdea(text: string) {
    setIdea(text);
    try {
      if (text) sessionStorage.setItem(draftKey, text);
      else sessionStorage.removeItem(draftKey);
    } catch { return; }
  }

  async function enter(kind: HomeEntry, id = pending?.kind === kind ? pending.id : crypto.randomUUID()) {
    const usesIdea = kind === "idea" || kind === "text";
    if (running.current || (usesIdea && !idea.trim())) return;
    running.current = true;
    setBusy(true);
    setError("");
    const action: Action = { kind, id };
    if (kind === "text") action.node = pending?.id === id ? pending.node : {
      id: crypto.randomUUID(), title: t("canvasNodes.kind.text"), writeId: crypto.randomUUID(),
    };
    setPending(action);
    try {
      if (isCreation(kind)) {
        window.history.replaceState({ ...window.history.state, homeCreation: action }, "");
      }
      const document = await openFromHome(action, idea, t);
      window.history.replaceState(null, "", workspaceProjectPath(id));
      if (usesIdea) changeIdea("");
      primeInitialWorkspace(document);
      onEnter(kind);
    } catch (reason) {
      setError(errorMessage(reason));
      setReload(value => value + 1);
      setBusy(false);
      running.current = false;
    }
  }

  return <HomePage
    projects={catalog?.projects ?? []} unreadable={catalog?.unreadable ?? []}
    onRename={async (project, name) => {
      try {
        const renamed = await renameWorkspaceProject(project, name);
        setCatalog(current => current && ({
          ...current,
          projects: current.projects.map(item => item.id === project.id ? { ...item, ...renamed } : item),
        }));
      } finally {
        setReload(value => value + 1);
      }
    }}
    lastId={lastWorkspaceProjectId()} loading={settledReload !== reload}
    openingId={busy ? pending?.id : undefined}
    busy={busy} idea={idea} onIdeaChange={changeIdea}
    error={catalogError ? (catalog ? t("canvas.project.refreshFailed") : catalogError) : error || (!busy && pending ? t("home.resume") : "")}
    initialCanvas={pending?.kind === "text"}
    canRetry={!!catalogError || (pending?.kind !== "idea" && pending?.kind !== "text") || !!idea.trim()}
    onStartNew={!catalogError && pending && isCreation(pending.kind) && (pending.kind === "blank" || idea.trim())
      ? () => void enter(pending.kind, crypto.randomUUID()) : undefined}
    onCreate={mode => void enter(mode)} onBlank={() => void enter("blank")}
    onOpen={(id, canvas) => void enter(canvas ? "resume" : "existing", id)}
    onRetry={() => {
      if (catalogError) setReload(value => value + 1);
      else if (pending) void enter(pending.kind, pending.id);
      else { setError(""); setReload(value => value + 1); }
    }}
  />;
}
