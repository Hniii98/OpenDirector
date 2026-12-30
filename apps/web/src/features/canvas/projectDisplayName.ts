import type { WorkspaceProject } from "../../backend/workspace";
import type { Translate } from "../../i18n/I18nProvider.tsx";

export function projectDisplayName(t: Translate, name: string, defaultNameIndex?: number | null) {
  if (defaultNameIndex == null) return name;
  return defaultNameIndex === 1
    ? t("canvas.project.defaultName")
    : t("canvas.project.defaultNameIndexed", { index: defaultNameIndex });
}

export function normalizeProjectName(text: string) {
  return text.normalize("NFKC").toLowerCase().trim().replace(/\s+/g, " ");
}

export function matchesProjectName(name: string, query: string) {
  if (!query) return true;
  const text = normalizeProjectName(name);
  return normalizeProjectName(query).split(" ").every(term => text.includes(term));
}

export function filterProjectNames(t: Translate, projects: WorkspaceProject[], query: string) {
  return projects
    .map((project) => ({
      project,
      displayName: projectDisplayName(t, project.name, project.defaultNameIndex),
    }))
    .filter(({ displayName }) => matchesProjectName(displayName, query));
}

export function sortedProjectNames(
  t: Translate, projects: WorkspaceProject[], locale: string, query = "", descending = false,
) {
  const order = new Intl.Collator(locale, { numeric: true });
  return filterProjectNames(t, projects, query).sort((a, b) =>
    order.compare(a.displayName, b.displayName) * (descending ? -1 : 1));
}
