import { clientPartitionId } from "./api.ts";
import { draftWriterId } from "./chatDrafts.ts";

type Field = "Chat" | "Prompt";

function key(projectId: string, field: Field) {
  return `opendirector.unapplied${field}.v1:${clientPartitionId}:${projectId}:${draftWriterId}`;
}

export function readFirstEditText(projectId: string, field: Field) {
  try {
    return sessionStorage.getItem(key(projectId, field)) ?? "";
  } catch {
    return "";
  }
}

export function saveFirstEditText(projectId: string, field: Field, text: string) {
  try {
    if (text) sessionStorage.setItem(key(projectId, field), text);
    else sessionStorage.removeItem(key(projectId, field));
    return true;
  } catch {
    return false;
  }
}
