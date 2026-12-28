import type { ProjectSnapshot } from "../../../contracts/generated.ts";
import type { CanvasDocument } from "../../providers/model.ts";
import type { SaveQueue, SaveQueueEntryOptions } from "../saveQueue.ts";

export interface AutosaveState {
  epoch: () => number;
  current: () => CanvasDocument;
}

export type PendingWorkspaceSave = {
  snapshot: CanvasDocument;
  saveView: boolean;
};

export function canRunScheduledAutosave(
  scheduledEpoch: number,
  snapshot: CanvasDocument,
  state: AutosaveState,
  blocked: boolean,
) {
  return (
    !blocked &&
    scheduledEpoch === state.epoch() &&
    state.current() === snapshot
  );
}

export function automaticSaveEntry(
  snapshot: CanvasDocument,
  scheduledEpoch: number,
  state: AutosaveState,
): SaveQueueEntryOptions {
  return {
    automatic: true,
    isCurrent: () =>
      scheduledEpoch === state.epoch() && state.current() === snapshot,
  };
}

export function enqueueWorkspaceSave(
  queue: SaveQueue<PendingWorkspaceSave>,
  snapshot: CanvasDocument,
  saveView: boolean,
  automatic: boolean,
  scheduledEpoch: number,
  state: AutosaveState,
) {
  if (!automatic) return queue.enqueue({ snapshot, saveView });
  return queue.enqueue(
    { snapshot, saveView },
    snapshot.id,
    automaticSaveEntry(snapshot, scheduledEpoch, state),
  );
}

export function installRefreshedProjection(
  projection: { baseline: CanvasDocument; basis: ProjectSnapshot },
  snapshot: ProjectSnapshot,
  document: CanvasDocument,
  invalidateAutosave: () => void,
) {
  invalidateAutosave();
  projection.baseline = document;
  projection.basis = snapshot;
  return document;
}
