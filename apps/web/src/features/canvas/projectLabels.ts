import type { WorkspaceProject } from "../../backend/workspace";
import { matchesProjectName, normalizeProjectName } from "./projectDisplayName.ts";

type Item = { project: WorkspaceProject; displayName: string };

export function withProjectLabel(name: string, label?: string) {
  return label ? `${name} · ${label}` : name;
}

export function matchesProjectLabel(displayName: string, label: string | undefined, query: string) {
  return matchesProjectName(label ? `${displayName} ${label}` : displayName, query);
}

export function queryAfterRename(items: readonly Item[], id: string, name: string, query: string) {
  if (matchesProjectName(name, query)) return query;
  const updated = items.map(item => item.project.id === id
    ? { project: { ...item.project, name, defaultNameIndex: undefined }, displayName: name }
    : item);
  return matchesProjectLabel(name, projectLabels(updated).get(id), query) ? query : name;
}

function directoryLabel({ path, id, name }: WorkspaceProject) {
  const leaf = path.split(/[\\/]/).filter(Boolean).at(-1)?.trim();
  if (!leaf || leaf.length > 16) return undefined;
  const key = normalizeProjectName(leaf);
  if (key === normalizeProjectName(name) || key === id.toLowerCase() || /^[.#]|^[a-z]:$/.test(key)) return undefined;
  return leaf;
}

function shortCodes(projects: WorkspaceProject[]) {
  const codes = projects.map(({ id }) => id.replaceAll("-", "").toUpperCase());
  for (let length = 4; length < 32; length++) {
    const prefixes = codes.map(code => code.slice(0, length));
    if (new Set(prefixes).size === codes.length) return prefixes;
    const suffixes = codes.map(code => code.slice(-length));
    if (new Set(suffixes).size === codes.length) return suffixes;
    if (length === 6) {
      for (let start = 1; start < 32 - length; start++) {
        const segment = codes.map(code => code.slice(start, start + length));
        if (new Set(segment).size === codes.length) return segment;
      }
    }
  }
  return codes;
}

export function projectLabels(items: readonly Item[]): ReadonlyMap<string, string> {
  const groups = new Map<string, WorkspaceProject[]>();
  for (const { project, displayName } of items) {
    const key = normalizeProjectName(displayName);
    const group = groups.get(key);
    if (group) group.push(project);
    else groups.set(key, [project]);
  }

  const labels = new Map<string, string>();
  for (const [name, projects] of groups) {
    if (projects.length < 2) continue;
    const leaves = projects.map(directoryLabel);
    const distinct = new Set(leaves.map(leaf => leaf && normalizeProjectName(leaf)));
    if (!distinct.has(undefined) && !distinct.has(name) && distinct.size === projects.length) {
      projects.forEach((project, i) => labels.set(project.id, leaves[i]!));
      continue;
    }

    const parts = shortCodes(projects);
    projects.forEach((project, i) => labels.set(project.id, "#" + parts[i]));
  }
  return labels;
}
