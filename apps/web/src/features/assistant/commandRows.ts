import type { ChatTool } from "../../backend/chat.ts";
import { commandText } from "./assistantActivity.ts";

export interface CommandRow extends ChatTool {
  source?: ChatTool;
  calls?: ChatTool[];
  terminal?: ChatTool;
}

function waitedJobsFailed({ name, waitOutcome }: ChatTool): boolean {
  return name === "opendirector job wait" && !!waitOutcome?.settled
    && Object.entries(waitOutcome.statuses ?? {}).some(([state, count]) => state !== "succeeded" && count > 0);
}

function rowStatus(calls: readonly ChatTool[], streaming: boolean): ChatTool["status"] {
  if (calls.some((call) => call.status === "running")) return "running";
  if (calls.some((call) => call.status === "failed" && !call.tolerated) || waitedJobsFailed(calls.at(-1)!)) return "failed";
  if (calls.some((call) => call.status === "interrupted")) return "interrupted";
  if (calls.some((call) => call.status === "complete")) return "complete";
  return streaming ? "running" : "failed";
}

function invocationRow(calls: ChatTool[], streaming: boolean): CommandRow {
  const first = calls[0]!;
  const last = calls.at(-1)!;
  const status = rowStatus(calls, streaming);
  const failures = status === "failed" ? calls.filter((call) => call.status === "failed") : [];
  const failure = failures.find((call) => !call.tolerated) ?? failures.at(-1);
  return {
    ...last,
    source: first,
    id: `run:${first.invocationId}`,
    name: first.name,
    textOffset: first.textOffset,
    status,
    error: failure?.error,
    code: failure?.code,
    message: failure?.message,
    ...(calls.length > 1 ? { calls } : {}),
  };
}

function invocationRows(tools: readonly ChatTool[], streaming: boolean): CommandRow[] {
  const groups = new Map<string, ChatTool[]>();
  for (const tool of tools) {
    const key = tool.invocationId ? `run:${tool.invocationId}` : `call:${tool.id}`;
    const group = groups.get(key);
    if (group) group.push(tool);
    else groups.set(key, [tool]);
  }
  return [...groups.values()].map((calls) => calls[0]!.invocationId
    ? invocationRow(calls, streaming)
    : { ...calls[0]!, source: calls[0]! });
}

interface ShellCommand {
  words: string[];
  joinedBy: ";" | "&&" | "||" | "|";
}

function shellCommands(text: string): ShellCommand[] | null {
  const commands: ShellCommand[] = [];
  const heredocs: { end: string; indented: boolean }[] = [];
  let words: string[] = [];
  let word: string | null = null;
  let quote = "";
  let joinedBy: ShellCommand["joinedBy"] = ";";
  let redirect: "" | "file" | "heredoc" | "indented" = "";
  const endWord = () => {
    if (word === null) return;
    if (!redirect) words.push(word);
    else if (redirect !== "file") heredocs.push({ end: word, indented: redirect === "indented" });
    redirect = "";
    word = null;
  };
  const endCommand = (next: ShellCommand["joinedBy"]) => {
    endWord();
    if (!words.length) return;
    commands.push({ words, joinedBy });
    words = [];
    joinedBy = next;
  };
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index]!;
    const next = text[index + 1];
    if (quote !== "'" && (char === "`" || (char === "$" && next === "("))) return null;
    if (quote) {
      if (char === quote) quote = "";
      else if (char === "\\" && quote === '"' && next !== undefined && '"\\$`\n'.includes(next)) {
        if (next !== "\n") word += next;
        index += 1;
      } else word += char;
    } else if (char === "'" || char === '"') {
      quote = char;
      word ??= "";
    } else if (char === "\\" && next !== undefined) {
      if (next !== "\n") word = (word ?? "") + next;
      index += 1;
    } else if (char === "(" || char === ")") {
      return null;
    } else if (char === "#" && word === null) {
      while (index + 1 < text.length && text[index + 1] !== "\n") index += 1;
    } else if (char === "<" || char === ">" || (char === "&" && next === ">")) {
      if (word !== null && /^\d+$/.test(word)) word = null;
      endWord();
      const operator = /^(?:&>>?|<<<|<<-?|<>|<&|>>|>&|>\||[<>])/.exec(text.slice(index, index + 3))![0];
      redirect = operator === "<<" ? "heredoc" : operator === "<<-" ? "indented" : "file";
      index += operator.length - 1;
    } else if (char === "\n") {
      endCommand(";");
      while (heredocs.length) {
        const { end, indented } = heredocs.shift()!;
        for (;;) {
          if (index + 1 >= text.length) return null;
          const stop = text.indexOf("\n", index + 1);
          const line = text.slice(index + 1, stop < 0 ? text.length : stop);
          index = stop < 0 ? text.length : stop;
          if ((indented ? line.replace(/^\t+/, "") : line) === end) break;
        }
      }
    } else if (char === "|" || char === "&" || char === ";") {
      if (char === "&" && next !== "&") return null;
      endCommand(char === ";" ? ";" : next === char ? `${char}${char}` as "&&" | "||" : "|");
      if (char !== ";" && (next === char || next === "&")) index += 1;
    } else if (/\s/.test(char)) {
      endWord();
    } else {
      word = (word ?? "") + char;
    }
  }
  endCommand(";");
  return quote || heredocs.length ? null : commands;
}

const PROGRAM = /(?:^|[\\/])opendirector(?:\.cmd|\.exe)?$/i;
const SILENT_HELPERS = new Set(["cd", "export", "set", "true", "sleep"]);
const PRINTING_HELPERS = new Set(["echo", "printf", "cat"]);
const FILTERS = new Set(["cat", "head", "tail", "grep", "jq", "sed", "sort", "uniq", "wc", "cut", "tr"]);

function isHelper(words: readonly string[], piped: boolean): boolean {
  const program = words[0]!;
  if (!piped) return SILENT_HELPERS.has(program) || PRINTING_HELPERS.has(program);
  return FILTERS.has(program) || (/^python3?$/.test(program) && words[1] === "-c");
}

const encoder = new TextEncoder();
export function commandHash(words: readonly string[]): string {
  let value = 0x811c9dc5;
  for (const byte of encoder.encode(words.join("\0"))) value = Math.imul(value ^ byte, 0x01000193);
  return (value >>> 0).toString(16).padStart(8, "0");
}

interface TerminalCall {
  row: CommandRow;
  hashes: string[];
  printsOwnText: boolean;
}

function terminalCall(row: CommandRow): TerminalCall | null {
  const source = row.invocationId ? null : commandText(row);
  if (!source?.includes("opendirector") || row.status === "interrupted" || row.error || row.message) return null;
  const commands = shellCommands(source) ?? [];
  const hashes: string[] = [];
  let endsWithProgram = false;
  let printsOwnText = false;
  for (const { words, joinedBy } of commands) {
    const command = words.slice(words.findIndex((word) => !/^\w+=/.test(word)));
    if (/^\w+=/.test(command[0]!)) continue;
    endsWithProgram = PROGRAM.test(command[0]!);
    if (endsWithProgram) hashes.push(commandHash(command.slice(1)));
    else if (!isHelper(command, joinedBy === "|")) return null;
    else if (joinedBy !== "|" && PRINTING_HELPERS.has(command[0]!)) printsOwnText = true;
  }
  const otherStepsSucceeded = endsWithProgram && hashes.length === 1
    && commands.every(({ joinedBy }, index) => !index || joinedBy === "&&");
  return hashes.length && (row.status !== "failed" || otherStepsSucceeded) ? { row, hashes, printsOwnText } : null;
}

const REQUEST_ID = /^cli:([0-9a-f-]{36})$/;
const DISTINCT_LENGTH = 20;
const TRUNCATED_LENGTH = 120;

function outputShows(terminal: CommandRow, text: string, length = Infinity): boolean {
  const start = text.slice(0, length);
  const forms = [start, JSON.stringify(start).slice(1, -1)];
  const shownIn = (source = "") => forms.some((form) => source.includes(form));
  return shownIn(terminal.result) && !shownIn(commandText(terminal) ?? "");
}

function outputProves({ row, printsOwnText }: TerminalCall, run: CommandRow, ranOnce: boolean): boolean {
  if (row.status === "running") return true;
  if (row.status === "failed" && run.status !== "failed") return false;
  if (run.error && !printsOwnText && outputShows(row, run.error)) return true;
  return (run.calls ?? [run.source!]).some(({ id, result = "" }) => {
    const requestId = REQUEST_ID.exec(id)?.[1];
    return (requestId && outputShows(row, requestId))
      || (!printsOwnText && result.length >= DISTINCT_LENGTH
        && outputShows(row, result, ranOnce ? TRUNCATED_LENGTH : Infinity));
  });
}

interface CommandGroup {
  terminals: TerminalCall[];
  runs: CommandRow[];
}

function matchRuns({ terminals, runs }: CommandGroup, position: Map<ChatTool, number>): Map<TerminalCall, CommandRow> {
  const ranOnce = runs.length === 1;
  const owners = ranOnce ? terminals.filter((terminal) => outputProves(terminal, runs[0]!, true)) : terminals;
  const at = (tool: ChatTool) => position.get(tool)!;
  const inTurn = owners.length === runs.length && owners.every((terminal, index) => {
    const run = runs[index]!;
    const next = owners[index + 1];
    return at(terminal.row.source!) < at(run.source!)
      && (!next || at(run.calls?.at(-1) ?? run.source!) < at(next.row.source!))
      && outputProves(terminal, run, ranOnce);
  });
  return new Map(inTurn ? owners.map((terminal, index) => [terminal, runs[index]!]) : []);
}

function foldTerminals(rows: CommandRow[], tools: readonly ChatTool[]): CommandRow[] {
  const groups = new Map<string, CommandGroup>();
  const group = (hash: string) => {
    const found = groups.get(hash) ?? { terminals: [], runs: [] };
    groups.set(hash, found);
    return found;
  };
  const calls: TerminalCall[] = [];
  for (const row of rows) {
    if (row.commandHash) group(row.commandHash).runs.push(row);
    const call = terminalCall(row);
    if (!call) continue;
    calls.push(call);
    for (const hash of call.hashes) group(hash).terminals.push(call);
  }
  const position = new Map(tools.map((tool, index) => [tool, index]));
  const matches = new Map([...groups].map(([hash, item]) => [hash, matchRuns(item, position)]));
  const folded = new Set<CommandRow>();
  for (const call of calls) {
    const runs = call.hashes.flatMap((hash) => matches.get(hash)!.get(call) ?? []);
    if (runs.length !== call.hashes.length) continue;
    folded.add(call.row);
    for (const run of runs) {
      run.terminal = call.row;
      if (call.row.status === "running" && run.status === "complete") run.status = "running";
    }
  }
  return rows.filter((row) => !folded.has(row));
}

export function commandRows(tools: readonly ChatTool[], streaming = false): CommandRow[] {
  return foldTerminals(invocationRows(tools, streaming), tools);
}
