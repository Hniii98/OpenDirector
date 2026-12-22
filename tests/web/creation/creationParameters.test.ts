import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import type { TestContext } from "node:test";
import {
  CreationClient,
  type CreationOperation,
  CreationCommandError,
  assetReference,
} from "../../../apps/web/src/backend/creationClient.ts";
import { CreationProjection } from "../../../apps/web/src/backend/creationProjection.ts";
import {
  backendAspectRatios,
  backendBlocker,
  backendResolutions,
  hasMusicReference,
  isGenerationModel,
  serviceGenerationSettings,
  type ModelConfig,
} from "../../../apps/web/src/backend/rules.ts";
import { generationDefaults } from "../../../apps/web/src/features/canvas/generationCatalog.ts";
import { createNode } from "../../../apps/web/src/features/providers/model.ts";
import type {
  ProjectSnapshot,
  GenerationSpec,
  CanvasItem,
  CommandReceipt,
} from "../../../apps/web/src/contracts/index.ts";
import { prepareProjectEditorItem } from "../../../apps/web/src/features/assistant/assistantResultEditors.ts";
import { assetSource } from "../../../apps/web/src/backend/assetSource.ts";
import { CreationEditorSession } from "../../../apps/web/src/backend/creationEditorSession.ts";
import { MediaPublication } from "../../../apps/web/src/backend/mediaPublication.ts";
import projectFixture from "../../fixtures/creation-project.json" with { type: "json" };

// Creation Parameters
{
  const cases = [
    {
      kind: "image",
      parameters: {
        size: "1536x1024",
        aspectRatio: "3:2",
        preset: "none",
        responseFormat: "url",
        outputFormat: "png",
      },
      patch: { aspectRatio: "2:3", resolution: "1024x1536" },
      expected: { size: "1024x1536", aspectRatio: "2:3" },
    },
    {
      kind: "video",
      parameters: {
        videoMode: "first_frame",
        durationSeconds: 8,
        aspectRatio: "9:16",
        resolution: "auto",
        generateAudio: false,
      },
      patch: { videoMode: "edit", durationSeconds: 5, audioEnabled: true },
      expected: { videoMode: "edit", durationSeconds: 5, generateAudio: true },
    },
    {
      kind: "audio",
      parameters: {
        voice: "voice-1",
        creationType: "audio",
        mode: "tts",
        taskType: "dubbing",
        subtitleAssetId: "7d2f43e9-6a1c-4f0e-9b2a-1c3d5e7f9a0b",
        voiceSelection: {
          connectionId: "connection-a",
          voiceId: "voice-1",
          source: "uploaded",
          name: "Narrator",
          hasReferenceAudio: true,
          embeddingDim: null,
          refText: "Hello",
        },
      },
      patch: { voiceName: "voice_2", voiceSelection: undefined },
      expected: {
        voice: "voice_2",
        voiceSelection: undefined,
        subtitleAssetId: "7d2f43e9-6a1c-4f0e-9b2a-1c3d5e7f9a0b",
      },
    },
    {
      kind: "audio",
      parameters: {
        voice: "voice-1",
        creationType: "audio",
        mode: "tts",
        taskType: "dubbing",
        subtitleAssetId: "7d2f43e9-6a1c-4f0e-9b2a-1c3d5e7f9a0b",
      },
      patch: { audioTask: "text2audio" },
      expected: { taskType: undefined, subtitleAssetId: undefined },
    },
    {
      kind: "audio",
      parameters: {
        voice: null,
        creationType: "music",
        mode: "tts",
        lyrics: "[verse]\n雨落在窗前",
        durationSeconds: 45,
      },
      patch: { lyrics: "", durationSeconds: 120 },
      expected: { creationType: "music", lyrics: "", durationSeconds: 120 },
    },
  ] as const;
  for (const scenario of cases)
    test(`${scenario.kind}${"creationType" in scenario.parameters ? ` (${scenario.parameters.creationType})` : ""}: saved parameters reopen, edit and submit from the same spec`, async () => {
      const base = JSON.parse(
        readFileSync(
          new URL("../../fixtures/creation-project.json", import.meta.url),
          "utf8",
        ),
      ) as ProjectSnapshot;
      const original = base.canvasItems.find(
        (i) => i.kind === "image" && i.binding.role === "generation",
      )!;
      const spec = {
        ...base.generationSpecs.find((s) => s.kind === "image")!,
        kind: scenario.kind,
        currentResultId: null,
        parameters: scenario.parameters,
      } as GenerationSpec;
      const item = {
        ...original,
        kind: scenario.kind,
        binding: {
          role: "generation",
          materialOverride: null,
          objectRef: { objectType: "generation_spec", id: spec.id },
        },
        editors: [],
      } as CanvasItem;
      const snapshot = {
        ...base,
        canvasItems: [item],
        generationSpecs: [spec],
        assets: [],
        references: [],
        editorDocuments: [],
        jobs: [],
        results: [],
      };
      const client = new CreationClient(base.project.id);
      client.install(snapshot);
      client.view = async () => ({
        projectId: client.id,
        clientId: crypto.randomUUID(),
        viewport: { x: 0, y: 0, zoom: 1 },
        selectedItemIds: [],
        activeEditorId: null,
        playheads: [],
        generationCounts: { [item.id]: 3 },
      });
      const batches: CreationOperation[][] = [];
      client.batch = async (operations) => {
        batches.push(operations);
        return undefined;
      };
      const projection = new CreationProjection(client);
      const restored = await projection.read();
      const settings = restored.nodes[0]!.data.settings!;
      assert.equal(
        settings.count,
        3,
        "batch count is view state, not per-job execution",
      );
      assert.equal(settings.modelConfigId, spec.modelConfigId);
      if (scenario.kind === "image") {
        assert.equal(settings.aspectRatio, "3:2");
        assert.equal(settings.resolution, "1536x1024");
      }
      if (scenario.kind === "video") {
        assert.equal(settings.videoMode, "first-last");
        assert.equal(settings.aspectRatio, "9:16");
        assert.equal(settings.audioEnabled, false);
        assert.equal(settings.resolution, "auto");
        assert.equal(settings.frameSlotsInitialized, true);
      }
      if (
        scenario.kind === "audio" &&
        scenario.parameters.creationType === "audio"
      ) {
        assert.equal(settings.voiceName, "voice-1");
        assert.deepEqual(
          settings.voiceSelection,
          "voiceSelection" in scenario.parameters
            ? scenario.parameters.voiceSelection
            : undefined,
        );
        assert.equal(settings.audioMode, "tts");
      }
      if (
        scenario.kind === "audio" &&
        scenario.parameters.creationType === "music"
      ) {
        assert.equal(settings.audioCreationType, "music");
        assert.equal(settings.lyrics, "[verse]\n雨落在窗前");
        assert.equal(settings.durationSeconds, 45);
      }
      projection.baseline = restored;
      projection.basis = snapshot;
      const next = structuredClone(restored);
      Object.assign(next.nodes[0]!.data.settings!, scenario.patch);
      await projection.save(next);
      const update = batches
        .flat()
        .find((op) => op.type === "generationSpec.update");
      assert.ok(update && update.type === "generationSpec.update");
      for (const [key, value] of Object.entries(scenario.expected)) {
        const parameters = update.payload.spec.parameters as Record<
          string,
          unknown
        >;
        if (value === undefined)
          assert.ok(!(key in parameters), `${key} is not sent`);
        else assert.equal(parameters[key], value);
      }
      assert.equal(update.payload.spec.id, spec.id);
      assert.equal(update.payload.spec.modelConfigId, spec.modelConfigId);
    });

  test("Creation Parameters — serviceGenerationSettings / generationDefaults", () => {
    // image controls and validation derive from declared protocol output choices
    {
      const config: ModelConfig = {
        id: crypto.randomUUID(),
        kind: "image",
        url: "http://fixture.invalid/v1",
        modelId: "fixture",
        protocol: "openai",
        connectionType: "self_hosted",
        authMode: "none",
        inputRules: {
          profile: "compatible",
          allowedKinds: ["text", "image"],
          maxImages: 8,
          maxVideos: 0,
          maxAudios: 0,
          videoModes: [],
          imageOutputs: [
            { aspectRatio: "1:1", size: "1024x1024" },
            { aspectRatio: "3:2", size: "1536x1024" },
          ],
        },
      };
      const settings = serviceGenerationSettings(
        {
          ...generationDefaults("image"),
          prompt: "test",
          modelConfigId: config.id,
          aspectRatio: "16:9",
        },
        config,
        [],
        true,
      );
      assert.equal(settings.aspectRatio, "auto");
      assert.equal(settings.resolution, "auto");
      assert.equal(backendBlocker(settings, [], [config]), null);
      assert.deepEqual(backendAspectRatios(settings, config), [
        "auto",
        "1:1",
        "3:2",
      ]);
      assert.deepEqual(
        backendResolutions({ ...settings, aspectRatio: "3:2" }, config),
        ["auto", "1536x1024"],
      );
      assert.match(
        backendBlocker({ ...settings, aspectRatio: "16:9" }, [], [config])!,
        /不支持/,
      );
      const changed = serviceGenerationSettings(
        { ...settings, aspectRatio: "1:1", resolution: "1536x1024" },
        config,
      );
      assert.equal(changed.resolution, "auto");
    }
    // an audio node composes with a music model and reads aloud with a speech model
    {
      const audioConfig = (protocol: ModelConfig["protocol"]): ModelConfig => ({
        id: crypto.randomUUID(),
        kind: "audio",
        url: "http://127.0.0.1:8240/v1",
        modelId: protocol === "vllm_omni_music" ? "m-a-p/YuE2-3B" : "tts",
        connectionType: "self_hosted",
        protocol,
        authMode: "none",
        inputRules: {
          profile: protocol === "vllm_omni_music" ? "vllm-omni-music" : "tts",
          allowedKinds: [],
          maxImages: 0,
          maxVideos: 0,
          maxAudios: 0,
          videoModes: [],
        } as unknown as ModelConfig["inputRules"],
      });
      const music = audioConfig("vllm_omni_music");
      const speech = audioConfig("openai");
      const reading = {
        ...generationDefaults("audio"),
        modelConfigId: speech.id,
        audioMode: "tts" as const,
        prompt: "温暖的钢琴与弦乐",
      };
      const composing = serviceGenerationSettings(
        { ...reading, modelConfigId: music.id },
        music,
        [],
        true,
      );
      // Speech nodes keep their 5 s default, which is no valid music length.
      assert.equal(composing.audioCreationType, "music");
      assert.equal(composing.durationSeconds, 30);
      assert.equal(backendBlocker(composing, [], [music, speech]), null);
      assert.match(
        backendBlocker({ ...composing, prompt: " " }, [], [music])!,
        /音乐风格/,
      );
      assert.match(
        backendBlocker({ ...composing, durationSeconds: 400 }, [], [music])!,
        /8–360/,
      );
      assert.match(
        backendBlocker({ ...composing, audioCreationType: "audio" }, [], [music])!,
        /音乐生成/,
      );
      const back = serviceGenerationSettings(
        { ...composing, modelConfigId: speech.id },
        speech,
        [],
        true,
      );
      assert.equal(back.audioCreationType, "audio");
      assert.equal(backendBlocker(back, [], [speech]), null);
    }
  });

  test("Creation Parameters — generationDefaults / backendBlocker", () => {
    // a music node follows a connected recording only through YuE2 and a transcription model
    {
      const audioConfig = (
        protocol: ModelConfig["protocol"],
        modelId: string,
        allowedKinds: string[],
      ): ModelConfig => ({
        id: crypto.randomUUID(),
        kind: "audio",
        url: "http://127.0.0.1:8240/v1",
        modelId,
        connectionType: "self_hosted",
        protocol,
        authMode: "none",
        inputRules: {
          profile:
            protocol === "vllm_omni_music" ? "vllm-omni-music" : "vllm-omni-score",
          allowedKinds,
          maxImages: 0,
          maxVideos: 0,
          maxAudios: allowedKinds.length,
          videoModes: [],
        } as unknown as ModelConfig["inputRules"],
      });
      const yue2 = audioConfig("vllm_omni_music", "m-a-p/YuE2-3B", ["audio"]);
      const minimax = audioConfig("vllm_omni_music", "MiniMax-Music3", []);
      const score = audioConfig("vllm_omni_score", "m-a-p/SheetSage2", []);
      const recording = createNode(
        "audio",
        { x: 0, y: 0 },
        { src: "data:audio/mpeg;base64,AA==", assetState: "ready" },
      );
      const settings = serviceGenerationSettings(
        {
          ...generationDefaults("audio"),
          modelConfigId: yue2.id,
          prompt: "爵士翻唱",
        },
        yue2,
        [],
        true,
      );
      assert.equal(isGenerationModel(score), false);
      assert.equal(hasMusicReference(settings, [], yue2), false);
      assert.equal(hasMusicReference(settings, [recording], yue2), true);
      // Without a reference the node composes from text alone, as before.
      assert.equal(backendBlocker(settings, [], [yue2]), null);
      assert.match(backendBlocker(settings, [recording], [yue2])!, /扒谱模型/);
      assert.equal(backendBlocker(settings, [recording], [yue2, score]), null);
      assert.equal(
        backendBlocker(
          { ...settings, scoreMode: "full" },
          [recording],
          [yue2, score],
        ),
        null,
      );
      assert.match(
        backendBlocker(
          { ...settings, modelConfigId: minimax.id },
          [recording],
          [minimax, score],
        )!,
        /不支持参照音乐/,
      );
      assert.match(
        backendBlocker({ ...settings, modelConfigId: score.id }, [], [score])!,
        /扒谱模型仅用于/,
      );
    }
    // video audio controls and validation consume declared audio choices
    {
      const config: ModelConfig = {
        id: crypto.randomUUID(), kind: "video", url: "https://fixture.invalid/v1",
        modelId: "fixture", protocol: "volcengine", connectionType: "api", authMode: "none",
        inputRules: { profile: "compatible", allowedKinds: ["text", "image"],
          maxImages: 8, maxVideos: 0, maxAudios: 0, videoModes: ["reference"], generateAudioOptions: [true] },
      };
      const settings = { ...generationDefaults("video"), modelConfigId: config.id,
        videoMode: "reference" as const, prompt: "test", audioEnabled: false };
      assert.equal(backendBlocker(settings, [], [config]), "当前视频适配器不支持关闭生成音频。");
      assert.equal(serviceGenerationSettings(settings, config, [], true).audioEnabled, true);
      const optional: ModelConfig = { ...config, inputRules: { ...config.inputRules, generateAudioOptions: [true, false] } };
      assert.equal(serviceGenerationSettings(settings, optional, [], true).audioEnabled, false);
      assert.notEqual(backendBlocker(settings, [], [optional]), "当前视频适配器不支持关闭生成音频。");
    }
    // official H3 derives frame slots and output ratios from model capabilities
    {
      const config: ModelConfig = {
        id: crypto.randomUUID(), kind: "video", url: "https://api.minimax.cn/v2", modelId: "MiniMax-H3",
        protocol: "minimax_video_v2", connectionType: "api", authMode: "bearer",
        inputRules: { profile: "minimax-h3-official", allowedKinds: ["text", "image", "video", "audio"],
          maxImages: 9, maxVideos: 3, maxAudios: 3, videoModes: ["first_frame", "reference"],
          frameRoles: ["first_frame", "last_frame"], aspectRatios: ["16:9", "9:16"],
          generateAudioOptions: [true], outputResolutions: ["768P", "2K"] },
      };
      const first = createNode("image", { x: 0, y: 0 });
      const last = createNode("image", { x: 500, y: 0 });
      for (const node of [first, last]) node.data.src = "data:image/png;base64,AA==";
      const settings = { ...generationDefaults("video"), modelConfigId: config.id, videoMode: "first-last" as const,
        firstFrameNodeId: first.id, lastFrameNodeId: last.id, resolution: "768P", durationSeconds: 5, prompt: "Animate" };
      assert.equal(backendBlocker(settings, [first, last], [config]), null);
      assert.deepEqual(backendAspectRatios({ ...settings, videoMode: "reference" }, config), ["auto", "16:9", "9:16"]);
      assert.deepEqual(backendAspectRatios(settings, config), ["auto"]);
      assert.match(backendBlocker(settings, [first], [config])!, /尾帧素材/);
      const local = { ...config, inputRules: { ...config.inputRules, frameRoles: null } };
      assert.match(backendBlocker(settings, [first, last], [local])!, /只支持首帧/);
    }
  });
}

// Creation Editor Session
{
  async function fixture() {
    const snapshot = JSON.parse(
      readFileSync(
        new URL("../../fixtures/creation-project.json", import.meta.url),
        "utf8",
      ),
    ) as ProjectSnapshot;
    const item = snapshot.canvasItems.find((i) => i.kind === "timeline")!;
    const client = new CreationClient(snapshot.project.id);
    client.install(snapshot);
    client.mediaUrl = async (id) => `blob:${id}`;
    client.textContent = async () => "fixture text";
    client.assetForSource = (src) =>
      snapshot.assets.find(
        (a) => `blob:${a.id}` === src || assetSource(client.id, a.id) === src,
      );
    client.view = async () => ({
      projectId: client.id,
      clientId: "fixture",
      viewport: { x: 0, y: 0, zoom: 1 },
      selectedItemIds: [],
      activeEditorId: null,
      playheads: [],
      generationCounts: {},
    });
    const projection = new CreationProjection(client);
    const document = await projection.read();
    projection.baseline = document;
    projection.basis = snapshot;
    return { client, projection, document, item, snapshot };
  }

  test("Creation Editor Session — fixture", async () => {
    // an open editor retains its version basis after another writer changes the document
    {
      const { client, document, item, snapshot } = await fixture();
      const session = new CreationEditorSession(client, document, item.id);
      const timeline = structuredClone(
        document.nodes.find((n) => n.id === item.id)!.data.timeline!,
      );
      timeline.fps = timeline.fps === 24 ? 30 : 24;
      const editorId =
        item.binding.role === "editor" ? item.binding.objectRef.id : "";
      const original = snapshot.editorDocuments.find((d) => d.id === editorId)!;
      client.install({
        ...snapshot,
        eventCursor: snapshot.eventCursor + 1,
        editorDocuments: snapshot.editorDocuments.map((d) =>
          d.id === editorId ? { ...d, revision: d.revision + 1 } : d,
        ),
      });
      client.command = async (_type, _payload, versions) => {
        assert.equal(versions?.some((v) => v.objectType === "canvas_item"), false);
        assert.equal(
          versions!.find((v) => v.id === editorId)!.revision,
          original.revision,
        );
        throw new CreationCommandError({
          issues: [{ code: "revision_conflict", message: "stale" }],
        } as unknown as CommandReceipt);
      };
      await assert.rejects(session.apply({ timeline }), /stale/);
      await assert.rejects(session.apply({ timeline }), /stale/);
      assert.equal(
        session.projection.basis.editorDocuments.find((d) => d.id === editorId)!
          .revision,
        original.revision,
      );
    }
    // unknown editor delivery reuses exact command, new IDs and inputs across retries
    {
      const { client, document, item } = await fixture();
      const session = new CreationEditorSession(client, document, item.id);
      const timeline = structuredClone(
        document.nodes.find((n) => n.id === item.id)!.data.timeline!,
      );
      timeline.width += 2;
      const calls: unknown[] = [];
      client.command = async (...args) => {
        calls.push(structuredClone(args));
        if (calls.length === 1) throw new TypeError("offline");
        return { status: "applied" } as CommandReceipt;
      };
      await assert.rejects(session.apply({ timeline }), /offline/);
      assert.throws(() => session.rebaseBasis(document));
      await session.apply({ timeline });
      assert.deepEqual(calls[0], calls[1]);
      assert.equal(
        session.projection.baseline.nodes.find((n) => n.id === item.id)!.data
          .timeline!.width,
        timeline.width,
      );
    }
    // failed view saving cannot roll back an acknowledged business save or cause resubmission
    {
      const { client, projection, document } = await fixture();
      const edited = structuredClone(document);
      edited.nodes[0]!.position.x += 40;
      let batches = 0;
      client.batch = async (operations) => {
        if (operations.length) batches++;
        return undefined;
      };
      client.view = async () => {
        throw new Error("view unavailable");
      };
      assert.equal(await projection.save(edited), true);
      assert.equal(projection.baseline, edited);
      assert.match(projection.viewError, /view unavailable/);
      await projection.save(edited);
      assert.equal(batches, 1);
    }
    // unchanged editor inputs still validate their original versions before rendering
    {
      const { client, document, item } = await fixture();
      const session = new CreationEditorSession(client, document, item.id);
      client.command = async (_type, payload, versions) => {
        assert.ok(
          "operations" in payload &&
            payload.operations.some((op) => op.type === "canvas.update"),
        );
        assert.ok(versions!.some((v) => v.objectType === "editor_document"));
        throw new CreationCommandError({
          issues: [{ code: "revision_conflict", message: "changed while open" }],
        } as unknown as CommandReceipt);
      };
      await assert.rejects(
        session.apply({
          timeline: document.nodes.find((n) => n.id === item.id)!.data.timeline,
        }),
        /changed while open/,
      );
    }
  });

  function sessionStore(t: TestContext) {
    const original = Object.getOwnPropertyDescriptor(
      globalThis,
      "sessionStorage",
    );
    const saved = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => saved.get(k) ?? null,
        setItem: (k: string, v: string) => saved.set(k, v),
        removeItem: (k: string) => saved.delete(k),
      },
    });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, "sessionStorage", original);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    });
    return saved;
  }

  test("a lost delivery survives a new editor session and resolves before a changed draft can be submitted", async (t) => {
    const saved = sessionStore(t);
    const { client, document, item } = await fixture();
    const timeline = structuredClone(
      document.nodes.find((n) => n.id === item.id)!.data.timeline!,
    );
    timeline.width += 2;
    const calls: unknown[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1) throw Error("unknown reply");
      return { status: "applied" } as CommandReceipt;
    };
    await assert.rejects(
      new CreationEditorSession(client, document, item.id).apply({ timeline }),
      /unknown reply/,
    );
    const resumed = new CreationEditorSession(client, document, item.id);
    await assert.rejects(
      resumed.apply({ timeline: { ...timeline, width: timeline.width + 2 } }),
      /上一次编辑保存已确认/,
    );
    assert.deepEqual(calls[0], calls[1]);
    assert.equal(saved.size, 0);
  });

  test("Creation Editor Session — dissolving a stack prepares one atomic edit and keeps its draft after rejection", async () => {
    // dissolving a stack prepares one atomic edit and keeps its draft after rejection
    {
      const { client, document, snapshot } = await fixture();
      const item = snapshot.canvasItems.find((i) => i.kind === "stack")!;
      const session = new CreationEditorSession(client, document, item.id);
      const original = structuredClone(document);
      const deliveries: unknown[] = [];
      client.command = async (_type, payload, versions) => {
        assert.ok("operations" in payload);
        assert.ok(
          payload.operations.some(
            (op) => op.type === "canvas.hide" && op.payload.itemId === item.id,
          ),
        );
        assert.ok(
          versions!.some(
            (v) =>
              v.objectType === "canvas_item" &&
              v.id === item.id &&
              v.revision === item.revision,
          ),
        );
        deliveries.push(structuredClone(payload));
        throw new CreationCommandError({
          issues: [{ code: "locked", message: "stack locked" }],
        } as unknown as CommandReceipt);
      };
      await assert.rejects(
        session.apply({ stack: { nodeIds: [], activeIndex: 0 } }),
        /stack locked/,
      );
      await assert.rejects(
        session.apply({ stack: { nodeIds: [], activeIndex: 0 } }),
        /stack locked/,
      );
      assert.deepEqual(deliveries[0], deliveries[1]);
      assert.deepEqual(document, original);
      assert.deepEqual(session.projection.baseline, original);
    }
    // timeline text fonts and immutable sources project both ways through the shared editor.save command
    {
      const { client, projection, document, item, snapshot } = await fixture();
      const font = snapshot.assets.find((a) => a.kind === "file")!,
        source = snapshot.assets.find((a) => a.kind === "text")!;
      const ref = (a: typeof font) => ({
        assetId: a.id,
        revision: a.revision,
        fingerprint: a.fingerprint,
        kind: a.kind,
      });
      const saved = snapshot.editorDocuments.find((d) => d.kind === "timeline")!;
      const enriched = {
        ...saved,
        data: {
          ...saved.data,
          fonts: [{ id: "font", title: "Fixture font", asset: ref(font) }],
          overlays: [
            {
              id: "a",
              start: 1,
              end: 3,
              text: "中文\nMixed",
              x: 0.1,
              y: 0.8,
              maxWidth: 0.8,
              fontId: "font",
              style: {
                fontSize: 18,
                color: "#FFFFFF",
                align: "center",
                lineHeight: 1.2,
                background: null,
                stroke: null,
              },
              sourceAsset: ref(source),
            },
          ],
        },
      };
      const view = await projection.editorData(enriched as never);
      assert.equal(view.timeline!.fonts![0]!.src, assetSource(client.id, font.id));
      assert.deepEqual(view.timeline!.overlays![0]!.source!.asset, ref(source));
      const node = document.nodes.find((n) => n.id === item.id)!;
      Object.assign(node.data, view);
      projection.baseline = structuredClone(document);
      const session = new CreationEditorSession(client, document, item.id);
      const edited = structuredClone(view.timeline!);
      edited.overlays![0]!.text = "Agent 与 UI 继续编辑";
      const operations: unknown[] = [];
      client.command = async (type, payload) => {
        operations.push({ type, payload });
        return { status: "applied" } as CommandReceipt;
      };
      await session.apply({ timeline: edited });
      const batch = operations[0] as {
        type: string;
        payload: {
          operations: {
            type: string;
            payload: { document: { data: Record<string, unknown> } };
          }[];
        };
      };
      const command =
        batch.type === "creation.batch"
          ? batch.payload.operations.find((o) => o.type === "editor.save")!
          : (operations[0] as (typeof batch.payload.operations)[number]);
      assert.equal(command.type, "editor.save");
      const data = command.payload.document.data as {
        fonts: { asset: unknown }[];
        overlays: { text: string; sourceAsset: unknown }[];
      };
      assert.equal(data.overlays[0]!.text, "Agent 与 UI 继续编辑");
      assert.deepEqual(data.fonts[0]!.asset, ref(font));
      assert.deepEqual(data.overlays[0]!.sourceAsset, ref(source));
      assert.ok(!JSON.stringify(data).includes("blob:"));
    }
  });

  test("unavailable text source keeps its immutable identity and fails saving rather than rewriting empty text", async () => {
    const { client, projection, snapshot } = await fixture();
    const saved = snapshot.editorDocuments.find((d) => d.kind === "timeline")!;
    const missing = {
      assetId: "00000000-0000-0000-0000-000000087999",
      revision: 1,
      fingerprint: "sha256:" + "b".repeat(64),
      kind: "text",
    };
    const font = snapshot.assets.find((a) => a.kind === "file")!;
    const formal = {
      ...saved,
      data: {
        ...saved.data,
        fonts: [
          {
            id: "font",
            title: "Fixture",
            asset: {
              assetId: font.id,
              revision: font.revision,
              fingerprint: font.fingerprint,
              kind: font.kind,
            },
          },
        ],
        overlays: [
          {
            id: "a",
            start: 1,
            end: 3,
            text: "Keep this",
            x: 0.1,
            y: 0.8,
            maxWidth: 0.8,
            fontId: "font",
            style: {
              fontSize: 18,
              color: "#FFFFFF",
              align: "center",
              lineHeight: 1.2,
              background: null,
              stroke: null,
            },
            sourceAsset: missing,
          },
        ],
      },
    };
    const view = await projection.editorData(formal as never);
    assert.deepEqual(view.timeline!.overlays![0]!.source!.asset, missing);
    assert.equal(view.timeline!.overlays![0]!.source!.src, undefined);
    client.writeText = async () => {
      throw new Error("must not create empty source");
    };
    const doc = await projection.read();
    projection.baseline = structuredClone(doc);
    const item = doc.nodes.find((n) => n.type === "timeline")!;
    const session = new CreationEditorSession(client, doc, item.id);
    await assert.rejects(session.apply({ timeline: view.timeline! }));
  });

  test("reopening an unplaced image resumes its prepared edit; a later independent edit uses a fresh item", async (t) => {
    const saved = sessionStore(t);
    const { client, snapshot } = await fixture();
    const asset = snapshot.assets.find(candidate => candidate.kind === "image")!;
    client.install({ ...snapshot, canvasItems: [] });
    const open = async () => {
      const target = { kind: "media" as const, asset, itemId: null };
      const { itemId, unplaced } = await prepareProjectEditorItem(client, target, () => ({ x: 0, y: 0 }));
      const basis = { ...client.snapshot, canvasItems: [unplaced!] };
      const document = await new CreationProjection(client).read(basis);
      return new CreationEditorSession(client, document, itemId, basis, unplaced);
    };
    const calls: Parameters<CreationClient["command"]>[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1) throw Error("lost before submit");
      return { status: "applied" } as CommandReceipt;
    };
    const original = await open();
    await assert.rejects(original.apply({ title: "Edited" }), /lost before submit/);
    const resumed = await open();
    assert.equal(resumed.itemId, original.itemId);
    await resumed.apply({ title: "Edited" });
    assert.deepEqual(calls[0], calls[1]);
    assert.equal(saved.size, 0);
    assert.notEqual((await open()).itemId, original.itemId);
  });

  async function movedImage() {
    const { client, document, snapshot } = await fixture();
    const image = snapshot.canvasItems.find(item => item.kind === "image")!;
    assert.ok(image.binding.role === "material");
    const source = image.binding.objectRef;
    const session = new CreationEditorSession(client, document, image.id);
    const moved = { ...image, revision: image.revision + 1, position: { x: 83, y: 71 } };
    session.projection.prepare = async () => ({
      operations: [{
        type: "canvas.applyEdit",
        payload: { itemId: image.id, editorId: image.editors[0]!.id, source, asset: { ...source, assetId: crypto.randomUUID() } },
      }],
      versions: [],
    });
    const reject = (commandId: string, objectId = image.id) => new CreationCommandError({
      status: "rejected", commandId, projectId: client.id, inputFingerprint: "test",
      changed: [], jobIds: [], eventCursor: null,
      issues: [{ code: "revision_conflict", objectId, message: "stale", field: null }],
    });
    const install = (item: typeof moved) => client.install({
      ...snapshot,
      eventCursor: snapshot.eventCursor + 1,
      canvasItems: snapshot.canvasItems.map(i => i.id === image.id ? item : i),
    });
    return { session, client, moved, install, reject };
  }

  test("an image move retries only the node version and preserves the new delivery on reply loss", async (t) => {
    const saved = sessionStore(t);
    const { session, client, moved, install, reject } = await movedImage();
    const calls: Parameters<CreationClient["command"]>[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1) {
        install(moved);
        throw reject(args[4]!);
      }
      if (calls.length === 2) throw new TypeError("offline");
      return { status: "applied" } as CommandReceipt;
    };
    await assert.rejects(session.apply({}), /offline/);
    const resumed = new CreationEditorSession(client, session.projection.baseline, moved.id);
    await resumed.apply({});
    assert.equal(saved.size, 0);
    const [original, retry, replay] = calls;
    assert.equal(calls.length, 3);
    assert.notEqual(original![4], retry![4]);
    assert.deepEqual(original![1], retry![1]);
    assert.deepEqual(retry![2], original![2]!.map(v =>
      v.objectType === "canvas_item" ? { ...v, revision: moved.revision } : v,
    ));
    assert.deepEqual(replay, retry);
  });

  test("image retry stops after one race and rejects non-position changes", async () => {
    for (const change of ["move", "lock", "source", "resize", "editor"]) {
      const { session, client, moved, install, reject } = await movedImage();
      if (change === "lock") moved.locked = true;
      if (change === "resize") moved.width++;
      if (change === "source") moved.binding = { role: "empty", draftSpec: null, manualText: null };
      let attempts = 0;
      client.command = async (_type, _payload, _versions, _preview, id) => {
        attempts++;
        install(moved);
        throw reject(id!, change === "editor" ? moved.editors[0]!.id : moved.id);
      };
      await assert.rejects(session.apply({}), /stale/);
      assert.equal(attempts, change === "move" ? 2 : 1, change);
    }
  });
}

// Media Publication
{
  const output = [
    {
      kind: "image" as const,
      src: "data:image/png;base64,eA==",
      mimeType: "image/png",
      title: "Output",
    },
  ];
  function setup(t: TestContext) {
    let snapshot = structuredClone(projectFixture) as ProjectSnapshot;
    const source = snapshot.assets.find((a) => a.kind === "image")!;
    const item = {
      ...snapshot.canvasItems.find((i) => i.kind === "image")!,
      binding: { role: "material" as const, objectRef: assetReference(source) },
    };
    snapshot = {
      ...snapshot,
      canvasItems: snapshot.canvasItems.map((i) => (i.id === item.id ? item : i)),
    };
    const client = new CreationClient(snapshot.project.id);
    client.install(snapshot);
    let imports = 0;
    t.mock.method(CreationProjection.prototype, "importResource", async () => {
      imports++;
      return { ...assetReference(source), assetId: crypto.randomUUID() };
    });
    return { client, snapshot, item, imports: () => imports };
  }
  function sessionStore(t: TestContext) {
    const original = Object.getOwnPropertyDescriptor(
      globalThis,
      "sessionStorage",
    );
    const saved = new Map<string, string>();
    Object.defineProperty(globalThis, "sessionStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => saved.get(k) ?? null,
        setItem: (k: string, v: string) => saved.set(k, v),
        removeItem: (k: string) => saved.delete(k),
      },
    });
    t.after(() => {
      if (original) Object.defineProperty(globalThis, "sessionStorage", original);
      else Reflect.deleteProperty(globalThis, "sessionStorage");
    });
    return saved;
  }
  test("unknown publication repeats exact fixed input and identities, acknowledged output does not submit twice", async (t) => {
    const { client, snapshot, item, imports } = setup(t);
    const calls: unknown[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1) throw Error("offline");
      return { status: "applied" } as CommandReceipt;
    };
    const publication = new MediaPublication(client, snapshot, item.id);
    await assert.rejects(publication.publish(output), /offline/);
    const ids = await publication.publish(output);
    assert.deepEqual(calls[0], calls[1]);
    assert.equal(imports(), 1);
    assert.deepEqual(await publication.publish(output), ids);
    assert.equal(calls.length, 2);
  });
  test("confirmed rejection retries the same imported outputs, keeps the original source version", async (t) => {
    const { client, snapshot, item, imports } = setup(t);
    const calls: any[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1)
        throw new CreationCommandError({
          issues: [{ code: "locked", message: "locked" }],
        } as unknown as CommandReceipt);
      return { status: "applied" } as CommandReceipt;
    };
    const publication = new MediaPublication(client, snapshot, item.id);
    await assert.rejects(publication.publish(output), /locked/);
    await publication.publish(output);
    assert.equal(imports(), 1);
    assert.deepEqual(calls[0].slice(0, 4), calls[1].slice(0, 4));
    assert.notEqual(calls[0][4], calls[1][4]);
  });
  test("a new editor session resolves a lost publication before sending changed output", async (t) => {
    const saved = sessionStore(t);
    const { client, snapshot, item, imports } = setup(t);
    const calls: unknown[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1) throw Error("lost reply");
      return { status: "applied" } as CommandReceipt;
    };
    await assert.rejects(
      new MediaPublication(client, snapshot, item.id).publish(output),
      /lost reply/,
    );
    await assert.rejects(
      new MediaPublication(client, snapshot, item.id).publish([
        { ...output[0], title: "Changed" },
      ]),
      /此前结果已保存/,
    );
    assert.deepEqual(calls[0], calls[1]);
    assert.equal(imports(), 1);
    assert.equal(saved.size, 0);
  });

  test("failed output preparation retains successful imports and retries the same upload handle", async (t) => {
    const { client, snapshot, item } = setup(t);
    t.mock.restoreAll();
    const handles: string[] = [];
    const reference = assetReference(
      snapshot.assets.find((a) => a.kind === "image")!,
    );
    client.importBlob = async (_blob, _name, _kind, handle) => {
      handles.push(handle!);
      if (handles.length === 2) throw Error("lost import reply");
      return { ...reference, assetId: crypto.randomUUID() };
    };
    client.command = async () => ({ status: "applied" }) as CommandReceipt;
    const publisher = new MediaPublication(client, snapshot, item.id);
    const outputs = [...output, { ...output[0], title: "Second" }];
    await assert.rejects(publisher.publish(outputs), /lost import reply/);
    await publisher.publish(outputs);
    assert.equal(handles.length, 3, "first successful import is reused");
    assert.equal(
      handles[1],
      handles[2],
      "unknown asset import keeps its upload identity",
    );
  });

  test("new local results retain normal node dimensions and avoid earlier published results", async (t) => {
    const { client, snapshot, item } = setup(t);
    const occupied = {
      ...item,
      id: crypto.randomUUID(),
      position: { x: item.position.x + item.width + 100, y: item.position.y },
    };
    client.install({
      ...snapshot,
      canvasItems: [...snapshot.canvasItems, occupied],
    });
    client.command = async (_type, payload) => {
      assert.ok("outputs" in payload);
      const placed = payload.outputs[0];
      assert.ok(
        (placed.position?.y ?? 0) >= occupied.position.y + occupied.height + 64,
      );
      assert.ok(placed.width! > 0 && placed.height! > 0);
      return { status: "applied" } as CommandReceipt;
    };
    await new MediaPublication(client, client.snapshot, item.id).publish(output);
  });

  test("reopening a refused publication reuses prepared assets instead of importing duplicate files", async (t) => {
    const saved = sessionStore(t);
    const { client, snapshot, item, imports } = setup(t);
    const calls: unknown[][] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1)
        throw new CreationCommandError({
          issues: [{ code: "locked", message: "locked" }],
        } as unknown as CommandReceipt);
      return { status: "applied" } as CommandReceipt;
    };
    await assert.rejects(
      new MediaPublication(client, snapshot, item.id).publish(output),
      /locked/,
    );
    await new MediaPublication(client, snapshot, item.id).publish(output);
    assert.equal(imports(), 1);
    assert.deepEqual(calls[0]!.slice(0, 4), calls[1]!.slice(0, 4));
    assert.notEqual(calls[0]![4], calls[1]![4]);
    assert.equal(saved.size, 0);
  });

  test("unplaced media keeps one hidden source across lost placement and publication replies", async (t) => {
    const saved = sessionStore(t);
    const { client, snapshot, imports } = setup(t);
    const audio = snapshot.assets.find(asset => asset.kind === "audio")!;
    const target = { kind: "media" as const, asset: audio, itemId: null };
    client.install({ ...snapshot, canvasItems: [] });
    const open = async () => {
      const targetItem = await prepareProjectEditorItem(client, target, () => ({ x: 200, y: 200 }));
      const item = targetItem.unplaced!;
      const basis = { ...client.snapshot, canvasItems: [item] };
      return { item, publication: new MediaPublication(client, basis, item.id, item) };
    };
    const { item, publication } = await open();
    const trimmed = [{ ...output[0], kind: "audio" as const, mimeType: "audio/wav", title: "Trim" }];
    const calls: Parameters<CreationClient["command"]>[] = [];
    client.command = async (...args) => {
      calls.push(structuredClone(args));
      if (calls.length === 1 || calls.length === 3) throw Error("lost reply");
      return { status: "applied" } as CommandReceipt;
    };
    assert.equal(calls.length, 0);
    await assert.rejects(publication.publish(trimmed), /lost reply/);
    const reopened = await open();
    assert.deepEqual(reopened.item, item);
    await assert.rejects(reopened.publication.publish(trimmed), /lost reply/);
    const ids = await reopened.publication.publish(trimmed);
    assert.deepEqual(calls[0], calls[1], "retry the same atomic show/hide command");
    assert.equal(calls[0][0], "creation.batch");
    assert.deepEqual(calls[0][1], { operations: [
      { type: "canvas.show", payload: { item } },
      { type: "canvas.hide", payload: { itemId: item.id } },
    ] });
    assert.deepEqual(calls[2], calls[3], "retry publication without creating the source again");
    assert.equal(calls[2][0], "canvas.publishMedia");
    assert.equal(calls[2][2]?.find(version => version.objectType === "canvas_item")?.id, item.id);
    assert.deepEqual(await reopened.publication.publish(trimmed), ids);
    assert.equal(saved.size, 0);
    assert.equal(imports(), 1);
    assert.equal(calls.length, 4);
  });

  test("motion rendered video publication projects a post_edit_result edge from the source motion node", async () => {
    const snapshot = structuredClone(projectFixture) as ProjectSnapshot;
    const templateVideo = snapshot.assets.find((a) => a.kind === "video")!;
    const motionEditorId = crypto.randomUUID();
    const execEditorId = crypto.randomUUID();
    const motionItemId = crypto.randomUUID();
    const videoItemId = crypto.randomUUID();
    const videoAssetId = crypto.randomUUID();
    const motionData = {
      presetId: null,
      width: 1920,
      height: 1080,
      fps: 30,
      duration: 4,
      audioVolume: 1,
      videoAudioVolume: 1,
      inputs: [],
      web: {
        version: 1 as const,
        baseWidth: 1920,
        baseHeight: 1080,
        theme: { background: "#0B1120", accentColor: "#4C7DF5", textColor: "#FFFFFF" },
        html: '<h1 data-clip-id="t1">Intro</h1>',
        css: "",
        script: "",
        overrides: {},
      },
    };
    const nextSnapshot: ProjectSnapshot = {
      ...snapshot,
      assets: [
        ...snapshot.assets,
        {
          ...templateVideo,
          id: videoAssetId,
          name: "Intro.mp4",
          path: `assets/${videoAssetId}`,
          fingerprint: "sha256:" + "a".repeat(64),
          provenance: {
            ...templateVideo.provenance,
            source: "rendered",
            sourceItemId: motionItemId,
            editorDocumentId: execEditorId,
            editorRevision: 1,
            sources: [],
          },
        },
      ],
      editorDocuments: [
        ...snapshot.editorDocuments,
        {
          id: motionEditorId,
          projectId: snapshot.project.id,
          revision: 1,
          schemaVersion: 1 as const,
          kind: "motion",
          inputConnections: [],
          data: motionData,
        },
        {
          id: execEditorId,
          projectId: snapshot.project.id,
          revision: 1,
          schemaVersion: 1 as const,
          kind: "motion",
          inputConnections: [],
          data: motionData,
        },
      ],
      canvasItems: [
        ...snapshot.canvasItems,
        {
          id: motionItemId,
          projectId: snapshot.project.id,
          revision: 1,
          kind: "motion",
          title: "Motion Source",
          position: { x: 100, y: 120 },
          width: 352,
          height: 198,
          zIndex: 0,
          parentId: null,
          locked: false,
          visible: true,
          color: "",
          tags: [],
          binding: {
            role: "editor",
            objectRef: { objectType: "editor_document", id: motionEditorId, kind: "motion" },
          },
        },
        {
          id: videoItemId,
          projectId: snapshot.project.id,
          revision: 1,
          kind: "video",
          title: "Intro.mp4",
          position: { x: 552, y: 120 },
          width: 352,
          height: 198,
          zIndex: 0,
          parentId: null,
          locked: false,
          visible: true,
          color: "",
          tags: [],
          editors: [],
          binding: {
            role: "material",
            objectRef: {
              assetId: videoAssetId,
              revision: 1,
              fingerprint: "sha256:" + "a".repeat(64),
              kind: "video",
            },
          },
        },
      ],
    };
    const client = new CreationClient(nextSnapshot.project.id);
    client.install(nextSnapshot);
    client.view = async () => ({
      projectId: client.id,
      clientId: crypto.randomUUID(),
      viewport: { x: 0, y: 0, zoom: 1 },
      selectedItemIds: [],
      activeEditorId: null,
      playheads: [],
      generationCounts: {},
    });
    const projection = new CreationProjection(client);
    const doc = await projection.read();
    const linkedEdge = doc.edges.find(
      (edge) => edge.source === motionItemId && edge.target === videoItemId,
    );
    assert.ok(linkedEdge, "Expected projected linked edge from motion node to rendered video node");
    assert.equal(linkedEdge.id, `publication:${videoItemId}:${videoAssetId}`);
    assert.equal(linkedEdge.intent, "post_edit_result");
  });
}

test("desktop archive restores motion HTML, CSS and script to project media", async (t) => {
  const project = crypto.randomUUID(), assetId = crypto.randomUUID();
  const token = `opendirector-archive://${crypto.randomUUID()}/${crypto.randomUUID()}/image%2Fpng`;
  const projection = new CreationProjection(new CreationClient(project));
  t.mock.method(projection, "importResource", async () => ({ assetId, kind: "image" }));
  const web = { html: `<img src="${token}">`, css: `background:url("${token}")`, script: `load("${token}")` };
  const motion = { web, inputs: [{ id: "photo", resource: { src: token, kind: "image", title: "A" } }] };
  const input = await projection["editorInput"]({ data: { motion } } as never, "motion");
  assert.equal(input.kind, "motion");
  if (input.kind !== "motion") return;
  for (const field of ["html", "css", "script"] as const)
    assert.equal(input.data.web?.[field], web[field].replace(token, `opendirector-asset://${project}/${assetId}`));
  assert.ok(!JSON.stringify(input).includes("opendirector-archive://"));
});
