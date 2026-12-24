import type { ChatMessage, RuntimeInfo } from "../../backend/chat";
import type { Translate } from "../../i18n/I18nProvider.tsx";
import type { MessageKey } from "../../i18n/types.ts";
import { storedCodexFailure } from "../../i18n/messages/zh-CN/assistant.ts";
import { defaultTranslate } from "./assistantTranslate.ts";

const BY_CODE: Record<string, MessageKey> = {
  dsh_workspace_denied: "assistant.failure.dsh.workspace",
  dsh_launch_denied: "assistant.failure.dsh.launch",
  dsh_sandbox_denied: "assistant.failure.dsh.sandbox",
  agent_cli_login: "assistant.failure.login",
  agent_cli_cleanup_failed: "assistant.failure.cleanup",
  agent_cli_exit: "assistant.failure.exit",
  agent_cli_output_invalid: "assistant.failure.output",
  context_budget_exceeded: "assistant.failure.budget",
  pi_compaction_failed: "assistant.failure.compaction",
};

type Failure = Pick<ChatMessage, "runtime" | "error" | "errorCode">;

export function codexFailure(message?: Failure): MessageKey | undefined {
  if (message?.runtime !== "codex") return;
  if ((!message.errorCode || message.errorCode === "operation_rejected") &&
      message.error === storedCodexFailure) return "assistant.codex.failed";
  switch (message.errorCode) {
    case "agent_cli_login": return "assistant.codex.login";
    case "agent_cli_configuration": return "assistant.codex.configuration";
    case "agent_cli_model": return "assistant.codex.model";
    case "agent_cli_turn_failed": return "assistant.codex.failed";
    case "agent_cli_exit": return "assistant.codex.exit";
    case "agent_cli_output_invalid": return "assistant.codex.output";
  }
}

export function codexSetupHint(status: RuntimeInfo["status"]): MessageKey | undefined {
  switch (status) {
    case "needs_login": return "assistant.codex.login";
    case "needs_configuration": return "assistant.codex.configuration";
    case "unknown": return "assistant.codex.unknown";
    case "not_installed": return "assistant.codex.install";
    case "unsupported_version": return "assistant.agent.status.unsupportedVersion";
  }
}

export function assistantFailureText(
  message: Failure & Pick<ChatMessage, "errorWorkspace">,
  t: Translate = defaultTranslate,
): string {
  const key = codexFailure(message) ?? (message.errorCode ? BY_CODE[message.errorCode] : undefined);
  if (key) return [t(key), message.errorWorkspace].filter(Boolean).join(" ");
  return message.error ?? "";
}
