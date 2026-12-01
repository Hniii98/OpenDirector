import { request } from "./api.ts";
import type { DesktopLinkedVideoSource } from "../desktop.ts";

export type LinkedSourceAvailability =
  | "online"
  | "offline"
  | "modified"
  | "unbound";

export interface LinkedClipDraft {
  schemaVersion: 1;
  timelineId: string;
  clipId: string;
  sourceId: string;
  title: string;
  durationSeconds: number;
  start: number;
  inPoint: number;
  outPoint: number;
  revision: number;
}

export interface LinkedClipSaveInput {
  timelineId: string;
  clipId: string;
  sourceId: string;
  title: string;
  durationSeconds: number;
  start: number;
  inPoint: number;
  outPoint: number;
  expectedRevision: number;
}

export interface LinkedDraftView {
  projectId: string;
  source: DesktopLinkedVideoSource | null;
  availability: LinkedSourceAvailability;
  reasonCode?: string | null;
  reason?: string | null;
  clip?: LinkedClipDraft | null;
}

export function linkedSourceContentUrl(projectId: string, sourceId: string, reload = 0): string {
  const url = `/api/creation/projects/${encodeURIComponent(projectId)}/linked-sources/${encodeURIComponent(sourceId)}/content`;
  return reload > 0 ? `${url}?reload=${reload}` : url;
}

export function getLinkedDraft(
  projectId: string,
  options?: AbortSignal | { sourceId?: string; signal?: AbortSignal },
): Promise<LinkedDraftView> {
  const signal = options instanceof AbortSignal ? options : options?.signal;
  const sourceId = options instanceof AbortSignal ? undefined : options?.sourceId;
  const query = sourceId ? `?sourceId=${encodeURIComponent(sourceId)}` : "";
  return request<LinkedDraftView>(
    `/creation/projects/${encodeURIComponent(projectId)}/linked-draft${query}`,
    { method: "GET", signal },
  );
}

export function saveLinkedDraft(
  projectId: string,
  payload: LinkedClipSaveInput,
): Promise<LinkedDraftView> {
  return request<LinkedDraftView>(
    `/creation/projects/${encodeURIComponent(projectId)}/linked-draft`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
}
