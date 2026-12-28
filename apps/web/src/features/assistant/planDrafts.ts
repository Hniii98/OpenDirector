import type { DecisionTask, PlanRecord } from "./decisionTypes.ts";

export interface PlanDraft {
  taskId: string;
  conversationId: string;
  revision: number;
  prompt: string;
  steps: string[];
  context: string;
  choices: Record<number, { action: "keep" | "redo"; operationId?: string }>;
  saving?: boolean;
}

export function planMatchesDraft(plan: PlanRecord, draft: PlanDraft) {
  return plan.revision > draft.revision && plan.summary === draft.prompt.trim() &&
    plan.steps.length === draft.steps.length && plan.steps.every((step, index) => {
      if (step.content !== draft.steps[index].trim()) return false;
      const choice = draft.choices[index];
      if (!choice) return true;
      const retained = !!choice.operationId && step.operationId === choice.operationId;
      return retained === (choice.action === "keep");
    });
}

type TaskIdentity = Pick<DecisionTask, "conversationId" | "taskId">;
export type PlanDrafts = ReturnType<typeof createPlanDrafts>;

export function createPlanDrafts() {
  const tasks = new Map<string, PlanDraft[]>();
  const listeners = new Set<() => void>();
  const key = (task: TaskIdentity) => `${task.conversationId}:${task.taskId}`;
  const get = (task: TaskIdentity) => tasks.get(key(task));

  return {
    get,
    clear: () => tasks.clear(),
    has: (draft: PlanDraft) => get(draft)?.includes(draft),
    pending: (id: string) => [...tasks.values()].flat().filter(d => d.saving && d.conversationId === id),
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    replace(draft: PlanDraft, next?: PlanDraft) {
      const drafts = get(draft) ?? [];
      const current = drafts.find(item => item.revision === draft.revision);
      if ((current || draft.saving) && current !== draft) return false;
      const updated = drafts.filter(item => item !== draft);
      if (next) updated.push(next);
      if (updated.length) tasks.set(key(draft), updated);
      else tasks.delete(key(draft));
      listeners.forEach(notify => notify());
      return true;
    },
  };
}
