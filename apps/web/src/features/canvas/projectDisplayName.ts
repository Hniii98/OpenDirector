import type { WorkspaceProject } from "../../backend/workspace";
import type { Translate } from "../../i18n/I18nProvider.tsx";

export function projectDisplayName(t: Translate, name: string, defaultNameIndex?: number | null) {
  if (defaultNameIndex == null) return name;
  return defaultNameIndex === 1
    ? t("canvas.project.defaultName")
    : t("canvas.project.defaultNameIndexed", { index: defaultNameIndex });
}

export function filterProjectNames(t: Translate, projects: WorkspaceProject[], query: string) {
  const needle = query.trim().toLocaleLowerCase();
  return projects
    .map((project) => ({
      project,
      displayName: projectDisplayName(t, project.name, project.defaultNameIndex),
    }))
    .filter(({ displayName }) => displayName.toLocaleLowerCase().includes(needle));
}
