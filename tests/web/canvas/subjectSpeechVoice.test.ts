import assert from "node:assert/strict";
import { test } from "node:test";
import { inheritedSubjectVoice } from "../../../apps/web/src/features/canvas/subjectSpeechVoice.ts";
import { copySubject, sameNodeData, subjectError } from "../../../apps/web/src/features/canvas/dataBoundary.ts";
import { applyCommand, createDocument, createNode, DEFAULT_SETTINGS } from "../../../apps/web/src/features/providers/model.ts";
import { deleteSelection, copySelection, pasteFragment } from "../../../apps/web/src/features/canvas/operations.ts";
import { parseDocument, serializeDocument } from "../../../apps/web/src/features/canvas/storage.ts";

for (const locked of [false, true])
test(`hiding a connected character preserves dialogue ownership through reopen and show (locked: ${locked})`, () => {
  const subject = createNode("subject", undefined, {
    subject: { description: "", category: "character", auxiliaries: [],
      defaultSpeechVoice: { modelConfigId: "speech", voiceName: "Vivian", voiceSelection: null } },
  });
  const lines = ["Vivian", "Ryan"].map((voiceName) => createNode("audio", undefined, {
    src: `https://example.test/${voiceName}.mp3`,
    settings: { ...DEFAULT_SETTINGS, modelConfigId: "speech", speechSubjectId: subject.id, voiceName },
  }));
  lines[1]!.locked = locked;
  const document = { ...createDocument(), nodes: [subject, ...lines], edges: lines.map((line) => ({
    id: crypto.randomUUID(), source: subject.id, target: line.id, intent: "generation_input" as const,
  })) };
  assert.equal(applyCommand(document, { type: "remove-nodes", ids: [subject.id] })
    .nodes.some((node) => node.id === subject.id), locked);
  for (const hidden of [
    applyCommand(document, { type: "hide-nodes", ids: [subject.id] }),
    deleteSelection(document, [subject.id], []),
  ]) {
    const saved = serializeDocument(hidden);
    assert.ok(saved.ok, JSON.stringify(saved));
    if (!saved.ok) return;
    const parsed = parseDocument(saved.value);
    assert.ok(parsed.ok);
    if (!parsed.ok) return;
    const reopened = parsed.value;
    for (const line of lines) {
      const actual = reopened.nodes.find((node) => node.id === line.id)!;
      assert.deepEqual(actual.data.settings, line.data.settings);
      assert.equal(actual.data.src, line.data.src);
    }
    assert.deepEqual(reopened.hiddenNodes, [subject]);
    const shown = applyCommand(reopened, { type: "add-nodes", nodes: reopened.hiddenNodes! });
    assert.deepEqual(shown.nodes, [...reopened.nodes, subject]);
    assert.equal(shown.hiddenNodes?.length, 0);
  }
  const disconnected = applyCommand(document, { type: "remove-edges", ids: document.edges.map((edge) => edge.id) });
  for (const line of lines)
    assert.deepEqual(disconnected.nodes.find((node) => node.id === line.id)?.data.settings, line.data.settings);
  const copied = pasteFragment(document, copySelection(document, [subject.id, ...lines.map((line) => line.id)]));
  const newSubject = copied.document.nodes.find((node) => copied.ids.includes(node.id) && node.type === "subject")!;
  for (const node of copied.document.nodes.filter((node) => copied.ids.includes(node.id) && node.type === "audio"))
    assert.equal(node.data.settings?.speechSubjectId, newSubject.id);
});

test("two dialogue lines inherit a subject default independently", () => {
  const subject = {
    description: "",
    category: "character",
    auxiliaries: [],
    defaultSpeechVoice: { modelConfigId: "speech", voiceName: "Vivian", voiceSelection: null },
  };
  assert.equal(subjectError(subject), null);
  const restored = copySubject(JSON.parse(JSON.stringify(subject)));
  const config = { id: "speech", kind: "audio", protocol: "openai", inputRules: {} } as Parameters<typeof inheritedSubjectVoice>[1];
  const first = inheritedSubjectVoice(restored.defaultSpeechVoice, config);
  const second = inheritedSubjectVoice(restored.defaultSpeechVoice, config);
  assert.ok(first && second);
  first.voiceName = "Ryan";
  assert.equal(second.voiceName, "Vivian");
  assert.equal(restored.defaultSpeechVoice?.voiceName, "Vivian");
  assert.equal(inheritedSubjectVoice(restored.defaultSpeechVoice, { ...config, id: "other" }), undefined);
  assert.equal(inheritedSubjectVoice(undefined, config), undefined);
});

test("a library default must match the current connection and include a selection", () => {
  const config = {
    id: "speech", kind: "audio", protocol: "openai",
    inputRules: { voiceLibrary: { connectionId: "original" } },
  } as Parameters<typeof inheritedSubjectVoice>[1];
  const binding = {
    modelConfigId: "speech", voiceName: "Vivian",
    voiceSelection: {
      connectionId: "original", voiceId: "Vivian", name: "Vivian",
      source: "builtin" as const, hasReferenceAudio: false, embeddingDim: null, refText: null,
    },
  };
  assert.deepEqual(inheritedSubjectVoice(binding, config)?.voiceSelection, binding.voiceSelection);
  const { voiceLibrary } = config.inputRules;
  assert.ok(voiceLibrary);
  const changed = {
    ...config, inputRules: {
      ...config.inputRules, voiceLibrary: { ...voiceLibrary, connectionId: "changed" },
    },
  };
  assert.equal(inheritedSubjectVoice(binding, changed), undefined);
  assert.equal(inheritedSubjectVoice({ ...binding, voiceSelection: null }, config), undefined);
  assert.equal(inheritedSubjectVoice(binding, { ...config, protocol: "vllm_omni_music" }), undefined);
});

test("canvas autosave detects setting and clearing a character voice", () => {
  const subject = { description: "", category: "character", auxiliaries: [] };
  const unbound = { kind: "subject", title: "Character", prompt: "", subject } as const;
  const bound = {
    ...unbound,
    subject: { ...subject, defaultSpeechVoice: { modelConfigId: "speech", voiceName: "Vivian", voiceSelection: null } },
  };
  assert.equal(sameNodeData(unbound, bound), false);
  assert.equal(sameNodeData(bound, unbound), false);
  assert.equal(sameNodeData(bound, { ...bound, subject: copySubject(bound.subject) }), true);
});
