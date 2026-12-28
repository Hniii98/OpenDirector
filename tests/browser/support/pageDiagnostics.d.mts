export interface DiagnosticRequest {
  url: string;
  method: string;
  resourceType: string;
  startedAt: number;
  status: number | null;
}

export interface DiagnosticState {
  pending: Map<unknown, DiagnosticRequest>;
  failed: Array<{ url: string; resourceType: string; error?: string }>;
  httpErrors: Array<{ url: string; resourceType: string; status: number }>;
  consoleErrors: string[];
  pageErrors: string[];
}

export interface DiagnosticsSnapshot {
  pendingModuleCount: number;
  pendingModules: Array<{
    url: string;
    method: string;
    resourceType: string;
    status: number | null;
    ageMs: number;
  }>;
  pendingRequestCount: number;
  pendingRequests: Array<{
    url: string;
    method: string;
    resourceType: string;
    status: number | null;
    ageMs: number;
  }>;
  failedRequests: Array<{ url: string; resourceType: string; error: string | null }>;
  httpErrors: Array<{ url: string; resourceType: string; status: number }>;
  consoleErrors: string[];
  pageErrors: string[];
  viteErrorOverlay: string | null;
  loadingText: string | null;
  editMode: string | null;
  browserSnapshotError: string | null;
}

export interface DiagnosticDescribeOptions {
  timeoutMs?: number;
}

export interface PageDiagnostics {
  state: DiagnosticState;
  describe(label?: string, options?: DiagnosticDescribeOptions): Promise<string>;
  dispose(): Promise<void>;
}

export const DIAGNOSTICS_EVALUATE_TIMEOUT_MS: number;
export const DIAGNOSTICS_CDP_TIMEOUT_MS: number;

export function createDiagnosticsSnapshot(
  state: DiagnosticState,
  extras?: {
    now?: number;
    viteErrorOverlay?: string | null;
    loadingText?: string | null;
    editMode?: string | null;
    browserSnapshotError?: string | null;
  },
): DiagnosticsSnapshot;

export function formatDiagnostics(label: string, snapshot: DiagnosticsSnapshot): string;

export function withFailureDiagnostics<T>(
  diagnostics: Pick<PageDiagnostics, "describe">,
  label: string,
  operation: () => Promise<T> | T,
): Promise<T>;

export interface AttachPageDiagnosticsOptions {
  cdpTimeoutMs?: number;
}

export function attachPageDiagnostics(
  page: unknown,
  options?: AttachPageDiagnosticsOptions,
): Promise<PageDiagnostics>;
