import assert from "node:assert/strict";
import test from "node:test";
import type { Translate } from "../../../apps/web/src/i18n/I18nProvider.tsx";
import { translate } from "../../../apps/web/src/i18n/messages.ts";
import { matchesProjectName, projectDisplayName, sortedProjectNames } from "../../../apps/web/src/features/canvas/projectDisplayName.ts";

test("project search matches separate terms, full-width digits and mixed case without renaming", () => {
  const projects = ["North Star · 10", "North Star · ２", "守灯人 · 第 99 集", "守灯人 · 第 9 集"]
    .map((name, index) => ({ name, id: String(index), path: String(index) }));
  const original = structuredClone(projects);
  const literal = () => assert.fail("manually chosen names should not be translated");
  const names = (query: string) =>
    sortedProjectNames(literal, projects, "zh-CN", query).map(row => row.displayName);
  assert.deepEqual(names("  ９９   守灯人  "), ["守灯人 · 第 99 集"]);
  assert.deepEqual(names("star NORTH"), ["North Star · ２", "North Star · 10"]);
  assert.deepEqual(names("Star 2"), ["North Star · ２"]);
  assert.deepEqual(names("Star 99"), []);
  assert.ok(matchesProjectName("North Star · ２", "  "));
  assert.deepEqual(projects, original);
});

test("only explicit default indices localize, even when a manual name looks automatic", () => {
  const zh = ((key, params) => translate("zh-CN", key, params)) as Translate;
  const en = ((key, params) => translate("en-US", key, params)) as Translate;
  const name = "未命名项目（2）";
  assert.equal(projectDisplayName(en, "", 1), "Untitled project");
  assert.equal(projectDisplayName(en, name, 2), "Untitled project (2)");
  assert.equal(projectDisplayName(zh, "Untitled project (2)", 2), name);
  assert.equal(projectDisplayName(en, name), name);
  assert.equal(projectDisplayName(zh, "Untitled project", null), "Untitled project");
});

test("punctuation searches are literal and descending order keeps episode numbers numeric", () => {
  const projects = ["Episode 2 [A+B]", "Episode 10 [A+B]", "Episode 1 [AB]"]
    .map((name, index) => ({ name, id: String(index), path: String(index) }));
  const literal = () => assert.fail("manually chosen names should not be translated");
  const matches = sortedProjectNames(literal, projects, "en-US", "[a+b]", true);
  assert.deepEqual(matches.map(({ project }) => project.id), ["1", "0"]);
  assert.deepEqual(sortedProjectNames(literal, projects, "en-US", "").map(({ project }) => project.id),
    ["2", "0", "1"]);
});
