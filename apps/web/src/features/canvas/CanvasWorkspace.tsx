import { useSyncExternalStore } from "react";
import { getEditingState, subscribeEditingState } from "../../backend/editSession.ts";
import { useEditSession } from "./workspace/EditSession.tsx";
import { ReactFlowProvider } from "@xyflow/react";
import { TooltipProvider } from "./TooltipButton";
import { WorkspaceView } from "./workspace/WorkspaceView.tsx";
import { useWorkspaceChrome } from "./workspace/useWorkspaceChrome.ts";
import { useWorkspaceDocument } from "./workspace/useWorkspaceDocument.ts";
import { useWorkspaceEditor } from "./workspace/useWorkspaceEditor.ts";
import { useWorkspaceGeneration } from "./workspace/useWorkspaceGeneration.ts";
import { useWorkspaceInteraction } from "./workspace/useWorkspaceInteraction.tsx";
import { useWorkspaceRuntime } from "./workspace/useWorkspaceRuntime.ts";
import { useWorkspaceSelection } from "./workspace/useWorkspaceSelection.ts";
import { useWorkspaceTransfer } from "./workspace/useWorkspaceTransfer.ts";

import type { HomeEntry } from "../home/Home";

type Props = { entry?: HomeEntry };

export default function CanvasWorkspace({ entry }: Props) {
  return (
    <TooltipProvider>
      <ReactFlowProvider>
        <Workspace entry={entry} />
      </ReactFlowProvider>
    </TooltipProvider>
  );
}

function Workspace({ entry }: Props) {
  const enterCanvas = entry !== undefined && entry !== "existing";
  const rt = useWorkspaceRuntime(enterCanvas, entry === "idea");
  const editing = useSyncExternalStore(subscribeEditingState, () => getEditingState(rt.doc.id));
  const readOnly = editing?.mode === "preview";
  useWorkspaceSelection(rt);
  useWorkspaceChrome(rt);
  useWorkspaceDocument(rt, readOnly);
  const editSession = useEditSession(rt);
  useWorkspaceEditor(rt, readOnly);
  useWorkspaceGeneration(rt, readOnly || editSession.working);
  useWorkspaceTransfer(rt, readOnly);
  useWorkspaceInteraction(rt, readOnly);
  return <WorkspaceView rt={rt} editingState={editing} editSession={editSession}
    enterCanvas={enterCanvas} />;
}
