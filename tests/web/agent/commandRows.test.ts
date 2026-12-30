import assert from "node:assert/strict";
import test from "node:test";
import type { ChatTool } from "../../../apps/web/src/backend/chat.ts";
import { activitySegments, replySections, requestLabel, toolCounts, toolDisplayStatus, toolLabel } from "../../../apps/web/src/features/assistant/assistantActivity.ts";
import { commandHash, commandRows } from "../../../apps/web/src/features/assistant/commandRows.ts";

let sequence = 0;
const tool = (name: string, extra: Partial<ChatTool> = {}): ChatTool =>
  ({ id: `cli:00000000-0000-4000-8000-${String(sequence += 1).padStart(12, "0")}`, name, status: "complete", textOffset: 0, ...extra });
const hash = (line: string) => commandHash(line.split(" ").slice(1));
const call = (invocationId: string, name: string, extra: Partial<ChatTool> = {}, line = `${name} --id 1`) =>
  tool(name, { invocationId, commandHash: hash(line), ...extra });
const terminal = (command: string, extra: Partial<ChatTool> = {}) =>
  tool("bash", { id: `deepseek:${sequence += 1}`, arguments: { command }, ...extra });
const output = (...lines: string[]) => JSON.stringify({ code: 0, out: lines.join("\n") });
const receipt = (item: ChatTool) => JSON.stringify({ commandId: item.id.slice(4), status: "applied" }, null, 2);
const ran = (command: string, ...runs: ChatTool[][]) =>
  terminal(command, { result: output(...runs.map((calls) => receipt(calls.at(-1)!))) });
const names = (tools: ChatTool[]) => commandRows(tools).map((row) => row.name);

const UPDATE = "opendirector canvas text update";
const update = (id: string) => [
  call(id, UPDATE, { arguments: { type: "object.get" } }),
  call(id, UPDATE, { arguments: { type: "asset.writeText" } }),
  call(id, UPDATE, { arguments: { type: "object.get" } }),
  call(id, UPDATE, { arguments: { type: "canvas.update" } }),
  call(id, UPDATE, { arguments: { type: "object.get" } }),
];

test("one command is one row that keeps every request", () => {
  const calls = update("a");
  const [row, ...rest] = commandRows(calls);
  assert.equal(rest.length, 0);
  assert.deepEqual(row!.calls, calls);
  assert.equal(toolLabel(row!), UPDATE);
  assert.equal(toolCounts([row!]).complete, 1);
  assert.deepEqual(row!.calls!.slice(0, 2).map((item) => requestLabel(item)), ["object.get", "asset.writeText"]);
  assert.equal(requestLabel(call("a", UPDATE)), UPDATE);
});

test("repeated and interleaved commands stay apart", () => {
  assert.equal(commandRows([...update("a"), ...update("b")]).length, 2);
  const [a, b] = [update("a"), update("b")];
  const rows = commandRows(a.flatMap((item, index) => [item, b[index]!]));
  assert.deepEqual(rows.map((row) => row.calls), [a, b]);
});

test("a row keeps its identity while requests arrive", () => {
  const calls = update("a");
  assert.equal(commandRows(calls.slice(0, 1))[0]!.id, commandRows(calls)[0]!.id);
});

test("a failure shows on the row unless the command expected it", () => {
  const read = (extra: Partial<ChatTool>) => [
    call("a", UPDATE), call("a", UPDATE, { status: "failed", error: "Stale", code: "stale", ...extra }), call("a", UPDATE),
  ];
  const [failed] = commandRows(read({}));
  assert.deepEqual([failed!.status, failed!.error, failed!.code], ["failed", "Stale", "stale"]);
  const [tolerated] = commandRows(read({ tolerated: true }));
  assert.deepEqual([tolerated!.status, tolerated!.error], ["complete", undefined]);
  assert.equal(tolerated!.calls![1]!.status, "failed");
});

test("running and interrupted requests decide the row status", () => {
  assert.equal(commandRows([call("a", UPDATE), call("a", UPDATE, { status: "running" })])[0]!.status, "running");
  assert.equal(commandRows([call("a", UPDATE), call("a", UPDATE, { status: "interrupted" })])[0]!.status, "interrupted");
});

test("a polled wait shows its last outcome", () => {
  const poll = (settled: boolean) => call("a", "opendirector job wait", {
    arguments: { type: "job.status" }, waitOutcome: { kind: "job.status", settled, satisfied: settled },
  });
  const [waiting] = commandRows([poll(false), poll(false)]);
  assert.equal(toolDisplayStatus(waiting!), "unsettled");
  const [settled, ...rest] = commandRows([poll(false), poll(true)]);
  assert.equal(rest.length, 0);
  assert.equal(toolDisplayStatus(settled!), "complete");
  assert.equal(toolLabel(settled!), "opendirector job wait job.status");
});

test("saved conversations without a command id are unchanged", () => {
  const saved = [tool(UPDATE), tool(UPDATE), tool("read_file", { id: "deepseek:x" })];
  assert.deepEqual(commandRows(saved).map((row) => row.source), saved);
});

test("a command that only failed an expected lookup is never complete", () => {
  const lookup = call("a", "opendirector asset import", { status: "failed", error: "No receipt", code: "missing_receipt", tolerated: true });
  assert.equal(commandRows([lookup], true)[0]!.status, "running");
  const [ended] = commandRows([lookup]);
  assert.deepEqual([ended!.status, ended!.code], ["failed", "missing_receipt"]);
  assert.equal(commandRows([lookup, call("b", UPDATE)], true)[0]!.status, "running");
});

test("the fingerprint matches the one the CLI computes", () => {
  assert.equal(commandHash([]), "811c9dc5");
  assert.equal(commandHash(["canvas", "text", "show", "--title", "分镜 1"]), "374032d1");
});

test("a terminal call folds into the commands whose output it shows", () => {
  const cases: [string, string[]][] = [
    [`${UPDATE} --id 1`, ["canvas", "text", "update", "--id", "1"]],
    [`cd "/tmp/a b" && X=1 opendirector --project 2 canvas text update --id 1 2>&1 | head -20`,
      ["--project", "2", "canvas", "text", "update", "--id", "1"]],
    [`cat > body.json <<'EOF'\n{"text": "a && rm $(x)"}\nEOF\n${UPDATE} --file body.json`,
      ["canvas", "text", "update", "--file", "body.json"]],
    [`# rename\n${UPDATE} --id 1 \\\n  --title "a; b\\n" 'c "d"'`,
      ["canvas", "text", "update", "--id", "1", "--title", "a; b\\n", 'c "d"']],
    [`cd work\n${UPDATE} --id 1 |& cat || true`, ["canvas", "text", "update", "--id", "1"]],
  ];
  for (const [command, words] of cases) {
    const calls = update("a").map((item) => ({ ...item, commandHash: commandHash(words) }));
    const shell = ran(command, calls);
    const rows = commandRows([shell, ...calls]);
    assert.equal(rows.length, 1, command);
    assert.equal(rows[0]!.terminal!.id, shell.id);
  }
  const [a, b] = [update("a"), [call("b", "opendirector canvas show")]];
  const line = `${UPDATE} --id 1 && opendirector canvas show --id 1`;
  assert.deepEqual(names([ran(line, a, b), ...a, ...b]), [UPDATE, "opendirector canvas show"]);
  assert.deepEqual(names([ran(line, a), ...a, ...b]), ["bash", UPDATE, "opendirector canvas show"]);
});

test("a terminal call stays when it is not exactly the recorded command", () => {
  const cases = [
    `${UPDATE} --help`,
    `${UPDATE} --id 2`,
    `echo ok # ; ${UPDATE} --id 1`,
    `ffmpeg -i a.mp4 b.png && ${UPDATE} --id 1`,
    `for id in 1 2; do ${UPDATE} --id $id; done`,
    `bash -lc "${UPDATE} --id 1"`,
    `${UPDATE} --id $(python3 make.py)`,
    `${UPDATE} --title "unclosed`,
    `cat <<EOF\n${UPDATE} --id 1`,
    `${UPDATE} --id 1 & echo started`,
    "grep -rn opendirector .",
  ];
  const calls = update("a");
  for (const command of cases) assert.deepEqual(names([ran(command, calls), ...calls]), ["bash", UPDATE], command);
  assert.deepEqual(names([ran(`${UPDATE} --id 1`, calls)]), ["bash"]);
  const saved = calls.map(({ invocationId, commandHash: omitted, ...item }) => item);
  assert.equal(commandRows([ran(`${UPDATE} --id 1`, calls), ...saved]).length, 6);
});

test("a terminal call whose output shows no request stays", () => {
  const calls = update("a");
  const line = `${UPDATE} --id 1`;
  for (const command of [`true || ${line}`, `${line} > out.json`, `${line} 2>&1 | head -20`, line]) {
    for (const out of ["", "{}", "skipped"]) {
      assert.deepEqual(names([terminal(command, { result: output(out) }), ...calls]), ["bash", UPDATE], command);
    }
  }
  const empty = call("b", UPDATE, { result: "{}" });
  assert.deepEqual(names([terminal(line, { result: output("{}") }), empty]), ["bash", UPDATE]);
});

test("output is matched as plain text and inside JSON", () => {
  const line = `${UPDATE} --id 1`;
  const read = call("a", UPDATE, { result: '{\n  "text": "a \\"quoted\\" scene"\n}' });
  const failed = call("b", UPDATE, { status: "failed", error: 'No node "scene".' });
  for (const wrap of [(text: string) => text, (text: string) => output(text)]) {
    assert.deepEqual(names([terminal(line, { result: wrap(read.result!) }), read]), [UPDATE]);
    assert.deepEqual(names([terminal(line, { status: "failed", result: wrap(failed.error!) }), failed]), [UPDATE]);
  }
});

test("a run that failed before its first request does not take the retry of the same command", () => {
  const line = "opendirector asset import note.md --kind text";
  const name = "opendirector asset import";
  const run = [
    call("a", name, { status: "failed", error: "No receipt", tolerated: true }, line), call("a", name, {}, line),
  ];
  const attempt = terminal(`${line} 2>&1 | head -20`, { result: output("File 'note.md' does not exist.") });
  const importer = "import subprocess; subprocess.run(['opendirector', 'asset', 'import'])";
  for (const retry of [`python3 make.py && ${line}`, "bash build.sh", `env A=1 ${line}`,
    "F=note.md; opendirector asset import $F --kind text", `cat > receipt.txt <<EOF\n$(${line})\nEOF`,
    `echo note.md | python3 -c "${importer}"`]) {
    assert.deepEqual(names([attempt, ran(retry, run), ...run]), ["bash", "bash", name], retry);
  }
  const antigravity = (tool: string, args: Record<string, string>, result = "") =>
    terminal("", { id: `antigravity:${tool}`, name: tool, arguments: args, result });
  const failedFirst = antigravity("run_command", { CommandLine: `${line} | head -20` }, "File 'note.md' does not exist.");
  assert.deepEqual(names([failedFirst, antigravity("write_file", { path: "note.md" }), ...run]),
    ["run_command", "write_file", name]);
  const direct = ran(line, run);
  const rows = commandRows([attempt, direct, ...run]);
  assert.deepEqual([rows[0], rows[1]!.terminal].map((row) => row!.id), [attempt.id, direct.id]);
});

test("an operation id that the command line already contains proves nothing", () => {
  const id = "2f3f02c3-0000-4000-8000-000000000001";
  const line = `opendirector --operation-id ${id} asset import note.md`;
  const run = call("a", "opendirector asset import", { id: `cli:${id}`, result: receipt(tool("", { id: `cli:${id}` })) }, line);
  const attempt = terminal(`echo ${id}; ${line} | head`, { result: output(id, "File 'note.md' does not exist.") });
  assert.deepEqual(names([attempt, run]), ["bash", "opendirector asset import"]);
  assert.deepEqual(names([attempt, ran(line, [run]), run]), ["bash", "opendirector asset import"]);
});

test("the start of a result that the command line already prints proves nothing", () => {
  const result = JSON.stringify({ kind: "node", text: `the "same" scene ${"again ".repeat(60)}`, revision: 3 }, null, 2);
  const run = call("a", UPDATE, { result });
  const start = result.slice(0, 200);
  for (const printed of [start, JSON.stringify(start).slice(1, -1)]) {
    const skipped = terminal(`printf '${printed}'; true || ${UPDATE} --id 1`, { result: output(start) });
    assert.deepEqual(names([skipped, run]), ["bash", UPDATE]);
  }
  assert.deepEqual(names([terminal(`${UPDATE} --id 1 | head -c 200`, { result: output(start) }), run]), [UPDATE]);
});

test("a command line that prints its own text is matched by request id only", () => {
  const result = JSON.stringify({ kind: "node", text: "the same scene ".repeat(20), revision: 3 }, null, 2);
  const run = call("a", UPDATE, { result });
  const failed = call("b", UPDATE, { status: "failed", error: "The text changed since it was read." });
  for (const step of ["cat node.json", 'printf "{\\n  \\"kind\\""', "echo $NODE"]) {
    for (const command of [`${step}; true || ${UPDATE} --id 1`, `${step} && ${UPDATE} --id 1`]) {
      assert.deepEqual(names([terminal(command, { result: output(result) }), run]), ["bash", UPDATE], command);
      assert.deepEqual(names([ran(command, [run]), run]), [UPDATE], command);
    }
    const attempt = terminal(`${step} && ${UPDATE} --id 1`, { status: "failed", result: output(failed.error!) });
    assert.deepEqual(names([attempt, failed]), ["bash", UPDATE], step);
  }
});

test("a shortened read result still identifies the only run of its command", () => {
  const result = JSON.stringify({ id: "a".repeat(36), revision: 3, text: "scene ".repeat(80) }, null, 2);
  const read = call("a", UPDATE, { result });
  const shell = (out: string) => terminal(`${UPDATE} --id 1 | head -c 300`, { result: output(out) });
  assert.deepEqual(names([shell(result.slice(0, 300)), read]), [UPDATE]);
  assert.deepEqual(names([shell(result.slice(0, 300)), read, shell(result.slice(0, 300)), call("b", UPDATE, { result })]),
    ["bash", UPDATE, "bash", UPDATE]);
});

test("a terminal call that failed folds only into the same command's own failure", () => {
  const error = "The text changed since it was read.";
  const shell = (status: ChatTool["status"], denied?: string, command = `${UPDATE} --id 1`) =>
    terminal(command, { status, error: denied, result: output(error) });
  const failed = call("a", UPDATE, { status: "failed", error });
  assert.deepEqual(names([shell("failed"), failed]), [UPDATE]);
  assert.deepEqual(names([shell("complete", undefined, `${UPDATE} --id 1 || true`), failed]), [UPDATE]);
  assert.deepEqual(names([shell("failed", undefined, `${UPDATE} --id 1; cat missing.log`), failed]), ["bash", UPDATE]);
  assert.deepEqual(names([terminal(`${UPDATE} --id 1`, { status: "failed", result: "sandbox refused" }), failed]), ["bash", UPDATE]);
  assert.deepEqual(names([shell("failed", "Denied"), failed]), ["bash", UPDATE]);
  for (const status of ["complete", "interrupted"] as const) {
    assert.deepEqual(names([shell("failed"), call("a", UPDATE, { status })]), ["bash", UPDATE], status);
  }
  const [row, ...rest] = commandRows([shell("running"), ...update("a")], true);
  assert.deepEqual([rest.length, row!.status], [0, "running"]);
});

test("parallel terminal calls fold only when each command has one possible owner", () => {
  const show = "opendirector canvas show";
  const [a, b, shown] = [update("a"), update("b"), [call("c", show)]];
  assert.deepEqual(names([ran(`${UPDATE} --id 1`, a), ran(`${show} --id 1`, shown), ...shown, ...a]), [show, UPDATE]);
  assert.deepEqual(names([ran(`${UPDATE} --id 1`, a), ran(`${UPDATE} --id 1`, b), ...a, ...b]),
    ["bash", "bash", UPDATE, UPDATE]);
});

test("the same command line run again folds only when its output proves which run it was", () => {
  const line = `${UPDATE} --id 1`;
  const run = (id: string, revision: number) => call(id, UPDATE, { result: `{\n  "text": "scene",\n  "revision": ${revision}\n}` });
  const shell = (out: string) => terminal(line, { result: output(out) });
  const [a, b] = [run("a", 1), run("b", 2)];
  const rows = commandRows([shell(a.result!), a, shell(b.result!), b]);
  assert.deepEqual(rows.map((row) => [row.id, row.terminal?.result?.includes('": 2')]), [["run:a", false], ["run:b", true]]);
  const apart = ["bash", UPDATE, "bash", UPDATE];
  assert.deepEqual(names([shell(b.result!), a, shell(a.result!), b]), apart);
  assert.deepEqual(names([shell("done"), a, shell("done"), b]), apart);
  assert.deepEqual(names([ran(line, [a]), a, shell(b.result!), b]), [UPDATE, UPDATE]);
});

test("a wait whose jobs did not all succeed fails like the command does", () => {
  const name = "opendirector job wait";
  const wait = (statuses: Record<string, number>, settled = true) => call("a", name, {
    arguments: { type: "job.status" }, waitOutcome: { kind: "job.status", settled, satisfied: settled, statuses },
    result: JSON.stringify({ jobs: [{ id: "00000000-0000-4000-8000-00000000000a", statuses }] }, null, 2),
  });
  const shown = (...calls: ChatTool[]) => toolDisplayStatus(commandRows(calls)[0]!);
  for (const state of ["failed", "cancelled", "interrupted"]) {
    assert.equal(shown(wait({ queued: 1 }, false), wait({ succeeded: 1, [state]: 1 })), "failed", state);
  }
  assert.equal(shown(wait({ succeeded: 2 })), "complete");
  assert.equal(shown(wait({ failed: 1, running: 1 }, false)), "unsettled");
  assert.equal(shown({ ...wait({ failed: 1 }), name: "opendirector job status" }), "complete");
  const failed = wait({ failed: 1 });
  const [row, ...rest] = commandRows([terminal(`${name} --id 1`, { status: "failed", result: output(failed.result!) }), failed]);
  assert.deepEqual([rest.length, row!.status, !!row!.terminal], [0, "failed", true]);
});

test("a long quoted argument is read in linear time", () => {
  const long = `opendirector canvas text show "<< ${"a".repeat(200_000)}"`;
  const started = performance.now();
  commandRows([terminal(long), ...update("a")]);
  assert.ok(performance.now() - started < 500);
});

test("text between two requests of one command stays out of the reply", () => {
  const text = "Checking.\n\nDone.";
  const message = {
    text, status: "complete" as const,
    tools: [call("a", UPDATE), call("a", UPDATE, { textOffset: 11 }), call("b", UPDATE, { textOffset: 11 })],
  };
  const rows = commandRows(message.tools);
  assert.deepEqual(replySections(message).reply, [{ type: "text", id: "tail", text: "Done." }]);
  const { segments } = activitySegments(message, rows);
  assert.deepEqual(segments.map((segment) => [segment.title, segment.tools.length]), [["", 1], ["Checking.", 1]]);
});

test("a repeated operation id keeps both command runs", () => {
  const rows = commandRows([
    call("a", UPDATE, { id: "cli:same", status: "failed", error: "Bad image" }), call("b", UPDATE, { id: "cli:same" }),
  ]);
  assert.deepEqual(rows.map((row) => row.status), ["failed", "complete"]);
});
