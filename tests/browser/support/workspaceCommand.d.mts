export interface WorkspaceCommandReceipt {
  status: string;
  issues?: Array<{ code: string; objectId?: string; message?: string }>;
  [key: string]: unknown;
}

export interface WorkspaceCommandOptions {
  projectId: string;
  type: string;
  payload: Record<string, unknown>;
  itemId?: string;
  call: (path: string, body: Record<string, unknown>) => Promise<WorkspaceCommandReceipt>;
  readProject: () => Promise<{ canvasItems: Array<{ id: string; revision: number }> }>;
  waitSaveIdle: () => Promise<void>;
  maxAttempts?: number;
  newCommandId?: () => string;
}

export function sendWorkspaceCommand(
  options: WorkspaceCommandOptions,
): Promise<WorkspaceCommandReceipt>;
