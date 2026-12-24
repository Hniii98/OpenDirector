import { voiceIssue } from "../../backend/voices.ts";
import type { SubjectSpeechVoice } from "../../contracts/generated.ts";
import type { ModelConfig } from "../../backend/rules.ts";
import type { GenerationSettings } from "../providers/model.ts";

export function inheritedSubjectVoice(
  binding: SubjectSpeechVoice | undefined,
  config: Pick<ModelConfig, "id" | "kind" | "protocol" | "inputRules">,
): Pick<GenerationSettings, "voiceName" | "voiceSelection"> | undefined {
  if (!binding || binding.modelConfigId !== config.id) return undefined;
  if (config.kind !== "audio" ||
      (config.protocol !== "openai" && config.protocol !== "bailian_audio") ||
      config.inputRules.audioTasks?.length) return undefined;
  const selection = binding.voiceSelection ?? undefined;
  const library = config.inputRules.voiceLibrary;
  if ((library && !selection) || voiceIssue(selection, library)) return undefined;
  return {
    voiceName: binding.voiceName,
    voiceSelection: selection ? { ...selection } : undefined,
  };
}
