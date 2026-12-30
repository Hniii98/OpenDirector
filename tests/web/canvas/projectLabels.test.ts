import assert from "node:assert/strict";
import test from "node:test";
import { matchesProjectLabel, projectLabels, queryAfterRename } from "../../../apps/web/src/features/canvas/projectLabels.ts";

function item(id: string, displayName: string, path = "/private/owner/" + id) {
  return { project: { id, name: "original", path }, displayName };
}

test("only duplicate displayed names get a label, and no directory ancestors are exposed", () => {
  const items = [
    item("a", "Pilot", "/private/owner/North/"),
    item("b", "Pilot", "C:\\private\\owner\\South"),
    item("c", "Pilot 2"),
  ];
  assert.deepEqual(projectLabels(items), new Map([["a", "North"], ["b", "South"]]));
  assert.equal(projectLabels([items[0], items[2]]).size, 0);
});

test("default project folders use short IDs that distinguish collisions across sort orders", () => {
  const items = [item("a1b2c0329", "未命名项目"), item("a1b2d0329", "未命名项目")];
  const expected = new Map([["a1b2c0329", "#A1B2C"], ["a1b2d0329", "#A1B2D"]]);
  assert.deepEqual(projectLabels(items), expected);
  assert.deepEqual(projectLabels(items.reverse()), expected);
});

test("visually equivalent names with identical directory labels must still be distinguishable", () => {
  const items = [item("bb00c329", "Café", "/family/Film"), item("ee90d892", "Cafe\u0301", "/work/Film")];
  assert.deepEqual(projectLabels(items), new Map([["bb00c329", "#BB00"], ["ee90d892", "#EE90"]]));
});

test("duplicate projects can be searched by their visible code, alone or with the name", () => {
  const items = [item("6374a91f", "未命名项目"), item("1f6e70bf", "未命名项目"), item("6374bddd", "Pilot")];
  const labels = projectLabels(items);
  const search = (query: string) => items.filter(({ displayName, project }) =>
    matchesProjectLabel(displayName, labels.get(project.id), query));
  for (const query of ["#6374", "6374", "未命名项目 #6374", "＃６３７４ 未命名"]) {
    assert.deepEqual(search(query), [items[0]]);
  }
  assert.deepEqual(search("1f6e"), [items[1]]);
  assert.deepEqual(search("pilot"), [items[2]]);
  assert.deepEqual(search("a91f"), []);
});

test("search includes the folder label and excludes its parent path", () => {
  const items = [item("a", "Pilot", "/private/owner/North"), item("b", "Pilot", "/work/South")];
  const labels = projectLabels(items);
  assert.ok(matchesProjectLabel("Pilot", labels.get("a"), "north PILOT"));
  assert.ok(!matchesProjectLabel("Pilot", labels.get("a"), "owner"));
  assert.ok(!matchesProjectLabel("Pilot", labels.get("b"), "north PILOT"));
});

test("a rename keeps matching folder or code searches and drops labels that no longer apply", () => {
  const folders = [item("a", "Pilot", "/work/North"), item("b", "Pilot", "/work/South")];
  assert.equal(queryAfterRename(folders, "a", "PILOT", "  north PiLot "), "  north PiLot ");
  assert.equal(queryAfterRename(folders, "a", "Final", "North"), "Final");

  const codes = [item("abcd1234", "Pilot"), item("ef567890", "Pilot")];
  assert.equal(queryAfterRename(codes, "abcd1234", "PILOT", "＃ａｂｃｄ"), "＃ａｂｃｄ");
  assert.equal(queryAfterRename(codes, "abcd1234", "Final", "#ABCD"), "Final");
  assert.equal(queryAfterRename(codes, "abcd1234", "Pilot 2", "pilot"), "pilot");
  assert.equal(projectLabels(codes).get("abcd1234"), "#ABCD");
});

test("folder labels must stay distinguishable under the same normalization used by search", () => {
  for (const other of ["North ２", "NORTH  2", "North\u00a02"]) {
    const items = [item("ab120000", "Pilot", "/private/North 2"), item("cd340000", "Pilot", "/work/" + other)];
    assert.deepEqual(projectLabels(items), new Map([["ab120000", "#AB12"], ["cd340000", "#CD34"]]));
  }
});

test("UUIDs differing only near the middle still yield short, searchable labels", () => {
  const items = ["a", "b"].map(value => item("33333333-3333-433" + value + "-8888-333333333333", "Pilot"));
  const labels = projectLabels(items);
  const first = labels.get(items[0].project.id)!;
  assert.match(first, /^#[A-F0-9]{4,6}$/);
  assert.ok(matchesProjectLabel("Pilot", first, first));
  assert.ok(!matchesProjectLabel("Pilot", labels.get(items[1].project.id), first));
  assert.deepEqual(projectLabels(items.reverse()), labels);
});

test("full-width names and reserved folder labels are searchable without rewriting names", () => {
  const items = [item("ab129999", "Pilot 2", "/work/＃1234"), item("cd349999", "Pilot　２", "/work/North")];
  const labels = projectLabels(items);
  assert.deepEqual(labels, new Map([["ab129999", "#AB12"], ["cd349999", "#CD34"]]));
  assert.ok(matchesProjectLabel(items[1].displayName, labels.get("cd349999"), "#cd34 pilot 2"));
  assert.equal(items[1].displayName, "Pilot　２");
});
