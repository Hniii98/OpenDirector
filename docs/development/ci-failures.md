# CI 失败模式
# CI failures

## Release Python suite (baseline 42263495)

Re-checked the eight failures reported for the release Python suite on upstream main
(`efc9dbe9`) with the locked dependencies. All eight now pass; the development between
the baseline and main resolved them, so no single targeted fix is responsible. The
verification ran locally on Python 3.12.3 rather than ubuntu-22.04 CI, so a maintainer
should confirm on a CI run before closing.

| Case | Baseline failure | Status |
| --- | --- | --- |
| `tests/test_agent_gateway.py::test_batch_hide_is_atomic_and_replayable` | description length 161 exceeds 120 | passes |
| `tests/test_cli.py::test_all_cli_business_commands_have_help` | `--file` / `--model` absent from rendered output | passes |
| `tests/test_cli.py::test_parser_error_shows_specific_command_help` | `--file` / `--model` absent from rendered output | passes |
| `tests/test_creation_generation_service.py::test_hidden_source_generation_frozen_history_restart_and_idempotent_command` | `IndexError: tuple index out of range` | passes |
| `tests/test_creation_storage.py::test_byte_verified_cache_detects_rewrites_with_unchanged_file_signature[head]` | expected `ProjectError` was not raised | passes |
| `tests/test_creation_storage.py::test_byte_verified_cache_detects_rewrites_with_unchanged_file_signature[ancestor]` | expected `ProjectError` was not raised | passes |
| `tests/test_runtime_readiness.py::test_runtime_catalog_can_skip_probes_and_check_one_harness` | `not_installed` instead of `checking` | passes |
| `tests/test_self_hosted.py::test_video_reference_acceptance_follows_model_rules` | expected `ProjectError` was not raised | passes |

The extra tool-lifecycle assertion from PR #158 run 42224427798 did not reproduce in
three consecutive local runs and is recorded as a separate follow-up.

The OpenCode hang tracked as #162 is unrelated and was not verified here.

本文件记录 Release checks 与 nightly 中已知的环境或时序敏感失败模式，以及区分偶发失败与真实回归的判别方法。修复一个模式后应更新本文件；出现新模式时补入新条目。已知时序敏感用例的清单见 [`scripts/nightly/flaky-watchlist.txt`](../../scripts/nightly/flaky-watchlist.txt)，nightly 的 flake triage lane 会按它输出波动率。

## 判别偶发失败与真实回归

- 先确认失败是否可复现于同一 SHA：对比该 commit 在同一分支上的近期运行结果；一个失败随后在同 SHA 上转绿，属于偶发信号，不属于该 PR 的回归。
- Python 套件失败时查看 nightly flake triage 的分类：`flaky`（失败子集重跑通过）与 `fail`（重跑仍失败）含义不同；watchlist 用例的 3 次连跑结果给出波动率。
- Release checks 先运行静态门禁，再并行运行 Python、前端/打包、浏览器旅程和桌面安装检查。测试线失败不取消其他测试线。最终汇总允许按变更范围跳过的检查和明确关闭的静态检查。判别时同时查看静态检查、各测试线和最终汇总。
- Release checks runs the static gate first, followed by independent Python, frontend/package, browser and desktop installer checks. The aggregate accepts skips justified by the change scope or an explicitly disabled static gate. Check the static result, individual jobs and aggregate when diagnosing a failure.

## Local model settings and restart checks / 本地模型设置与重启检查

- [Live folders](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/51941879905/job/160594234642) received HTTP 409 while the picker still ignored Escape. Delay response parsing to reproduce the blocked Settings click. Wait for the picker alert, press Escape and verify the picker closes. / 文件夹选择器收到 409 时仍可能忽略 Escape。延迟解析响应可复现设置按钮被遮挡。应等错误提示出现后再按 Escape，并确认选择器已关闭。
- [Windows x64 MOSS](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/51941879905/job/160594234701) reached ready, then a connection reset preceded a restart blocked by the first host’s `manager.lock`. Check the first host’s shutdown before investigating the cleanup error. Match the desktop server’s graceful shutdown deadline and verify the server thread exits before restart. / Windows x64 上 MOSS 首次启动成功，连接重置后重启却遇到旧服务仍持有的 `manager.lock`。先检查首次关闭过程，再处理临时目录清理错误。冒烟测试应与桌面服务使用相同的优雅关闭时限，重启前确认服务线程已退出。
- [MOSS cold start](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/51947355476/job/160611554531) timed out about 12 seconds after the last fixture weight request. Check the stage in the browser log. Stage 3 gets a separate deadline of `manager.start_timeout` plus 30 seconds for registration and polling. Verify **Done**, the saved model selection, stop, and restart without new downloads. / MOSS 最后一次请求测试权重约 12 秒后，浏览器等待超时。先查看日志中的部署阶段。第 3 阶段单独计时，在 `manager.start_timeout` 基础上为注册和轮询预留 30 秒。仍需验证**完成**、保存的模型选择、停止及重启复用权重。
- [MOSS setup](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/51947355476/job/160620426927) timed out in stage 1 at 13% of the portable archive from `gh-proxy.com`. Check the source and speed before investigating cleanup errors. Only the smoke workspace disables `comfyui-portable` mirrors. It downloads the archive and extractor directly from GitHub and verifies their checksums. / MOSS 第 1 阶段从 `gh-proxy.com` 下载便携包至 13% 时超时。先检查下载源和速度，再排查清理错误。仅冒烟测试工作区禁用 `comfyui-portable` 镜像，直接从 GitHub 下载便携包和解压工具并校验文件。

## 已知时序敏感模式（2026-11 观测）

| 模式 | 涉及用例 | 现象 |
| --- | --- | --- |
| CLI 帮助文本受 ANSI 与终端宽度影响 | `test_cli.py::test_all_cli_business_commands_have_help`、`test_cli.py::test_parser_error_shows_specific_command_help` | 着色帮助输出导致断言不稳定 |
| worker 调度时序竞争 | `test_tool_lifecycle.py::test_another_live_worker_is_not_marked_interrupted`（`running` 与 `queued`）、`test_agent_gateway.py::test_batch_hide_is_atomic_and_replayable`（计数上限） | 并发 worker 状态翻转先于断言 |
| 字节校验缓存重写探测 | `test_creation_storage.py::test_byte_verified_cache_detects_rewrites_with_unchanged_file_signature[head]`、`[ancestor]` | 文件签名不变时缓存行为受探测顺序影响 |
| runtime readiness 探针状态 | `test_runtime_readiness.py::test_runtime_catalog_can_skip_probes_and_check_one_harness`（`not_installed` 与 `checking`） | 探针进行中状态被断言捕获 |
| 生成服务重启历史 | `test_creation_generation_service.py::test_hidden_source_generation_frozen_history_restart_and_idempotent_command` | 重启路径上偶发 IndexError |
| 视频参考验收规则 | `test_self_hosted.py::test_video_reference_acceptance_follows_model_rules` | 同一输入偶发不同判定 |

以上用例已于 2026-11-07 登记 watchlist，由 nightly 观测波动率；修复后从 watchlist 与本表移除。

## Canvas backup during reload / 刷新时的画布备份

[Session handoff](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/52091624926/job/161071971571) counted one POST before a recovery choice. The hosted log lacks the request body. Locally, delaying navigation and triggering `visibilitychange` reproduced that count when the outgoing document retried the latest failed rename. Keep the simulated 503 for that exact page ID and body. Count every POST from the new document and verify the saved title and backup across two reloads.

线上交接测试在用户选择前计到一次 POST，日志未记录请求正文。本地延迟导航并触发 `visibilitychange` 后，旧页面重试最新一次失败的改名，复现了相同计数。仅当页面 ID 和请求正文都与该失败请求一致时，重试才继续返回模拟的 503。新页面的每次 POST 都要计数，并在两次刷新后核对服务端标题和本地备份。

## Canvas reload stuck on Suspense fallback (Issue #1417) / 画布 reload 停在 Suspense 加载页

**Hosted observation:** [Release checks run 51964514401 attempt 1 job 160665297534](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/51964514401/job/160665297534) (`checks / browser (isolated, 6/6)`, head `d8cf9413bcccbc34f176f3cf607e2755668e4b44`) failed `tests/browser/canvas/welcome_draft_preview.mjs:64` in zh-CN after 30 seconds waiting for `[data-edit-mode="edit"]` following `owner.reload()`; en-US passed and 7/8 shard workflows passed. The page remained on `App.tsx`'s `canvas-loading-screen` (`Opening canvas…`) while `open-canvas` returned HTTP 200 with `editing.mode === "edit"`. The hosted log proves the symptom, not which module request was pending.

**Verified local mechanism:** Reproduced on supported Node v24.22.1 (3 failures within the first 10 reload loops before stopping at the failure cap) and container Node v22.24.0 (3/20), using Playwright 1.58.2 headless shell (`chromium_headless_shell-1208`, Google Chrome for Testing 145.0.7632.6); system Chromium 156.0.8078.149 did not reproduce. With `owner.route("**/open-canvas", ..., { times: 1 })` delaying 300 ms during `owner.reload()`, CDP `Network.requestWillBeSent` showed individual Vite module requests (for example `NodeInfoButton.tsx` and `ProjectSelector.tsx`) left pending with no response when the one-shot route was removed; Playwright `page.on("request")` did not report them, Vite logged no transform error, and all fetched modules returned 200. Removing interception passed 25/25 loops, keeping the route without `times: 1` passed 15/15, and delaying `/open-canvas` through an `addInitScript` fetch wrapper passed 25/25 and then 4 consecutive full en-US/zh-CN runs. This establishes a demonstrated test-harness failure mechanism; it does not prove every historical hosted timeout had the same pending requests.

**Diagnostics and repeatable checks:** `welcome_draft_preview.mjs` now guards owner initial load, owner reload (including missing response, response body, assertions and edit-mode wait), and preview load/takeover/reload with bounded diagnostics. `attachPageDiagnostics` bounds CDP session creation, `Network.enable`, and `detach` (500 ms default), falling back to Playwright events when CDP setup stalls; `pageDiagnostics.describe` captures Node/CDP pending state before a bounded `page.evaluate` (1000 ms default), and `withFailureDiagnostics` preserves the original failure. Reproducible checked-in coverage: `node --test tests/web/ci/pageDiagnostics.test.ts` exercises CDP attachment, pending modules with missing responses, injected HTTP 500/console/page errors, never-resolving CDP setup/teardown and `evaluate`, throwing `evaluate`, Playwright-event fallback, disposal and original-error preservation. Full browser check from a fresh checkout: start the isolated fixture API and Vite server as in `.github/workflows/release-checks.yml` (with `CREATION_WEB_URL=http://127.0.0.1:5179`, `CREATION_API_URL=http://127.0.0.1:8019`, and the CI-provided Playwright module/browser environment), then run the repository entry point `npm run test:browser -- --shard 6/6` (includes `welcome_draft_preview.mjs`; 4 consecutive runs passed both locales).

Issue #1417 的线上日志确认了等待 `owner.reload()` 进入画布时超时并停在 `App.tsx` 加载页的现象，但不能证明具体 pending 模块。本地在受支持 Node v24.22.1（前 10 轮达到 3 次失败上限）与容器 Node v22.24.0（3/20）上，使用 Playwright 1.58.2 自带 Chromium 145.0.7632.6 headless shell 复现（系统 Chromium 156.0.8078.149 未复现）：一次性 `owner.route(..., { times: 1 })` 在 reload 期间被移除时，个别 Vite 模块请求会停留在 CDP pending 状态且不被 Playwright request 事件报告；移除拦截或改用 `addInitScript` 延迟 `fetch("/open-canvas")` 后连续多轮通过。该机制说明测试环境的失败类型，不等同于证明所有历史线上超时均由同一批 pending 请求导致。

## Workspace keyboard upload / 工作区键盘上传

[Nightly #34](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47300922130/job/144931968554)
failed at `workspace_modes.mjs:789`, waiting for `filechooser` after End focused
the upload button. A Chromium probe with Playwright 1.58.2 reproduced this
failure shape by delaying file-chooser interception enablement by 150 ms.
The page now keeps a chooser listener active before navigation and retains
the End-to-Enter keyboard sequence, while checking one event and the original
saved bytes. This addresses the demonstrated subscription race; it does not
prove that race caused the original CI failure.

Nightly #34 在 End 将焦点移到上传按钮后，等待 `filechooser` 超时。
本地将 Playwright 1.58.2 的文件选择器拦截启用延迟 150 ms，复现了相同错误形态。
测试现提前订阅事件，保留 End 获得焦点后直接发送 Enter 的操作，并校验只打开一次选择器及保存后的原始字节。
这修复了已复现的订阅竞态，但不能证明原 CI 就发生了同样的时序。

Set `CREATION_BROWSER_EVIDENCE` to an output directory to retain the workspace
input-event ring and failure screenshot, plus a trace covering the rail and
later checks. The production lane sets it and uploads complete script logs
and evidence under `production-browser-results`. On Windows, wait until the
original provider has entered the closed generation gate before sending chat:
the published `running` snapshot alone can still overlap the generation
checkpoint and reject the draft flush with `storage_busy`. This preserves both
running tasks for the mode-switch assertions without retrying any submission.
For isolated local validation, give the native skill reader writable
`XDG_DATA_HOME`, `XDG_CACHE_HOME` and `XDG_STATE_HOME` directories; a denied global
OpenCode log otherwise rejects the turn with `agent_dependency_unavailable`.
Windows, Node 24.14.1 and Chromium 145 passed the isolated bilingual rail,
delayed-subscription and full production-preview and dev-server checks. Linux CI and the
required Node 24.22.1 runtime remain separate validation.

设置 `CREATION_BROWSER_EVIDENCE` 可保留最近的输入事件、失败截图以及工具栏之后检查的 trace。
生产通道自动设置并将完整脚本日志和证据上传到 `production-browser-results`。
Windows 中等待原生成任务实际进入受控等待后再发送助手消息，避免仅看到 `running` 快照时，
草稿保存仍与生成状态提交争锁；保留两个运行中任务的模式切换断言，不重试提交。
本地验证还需为原生技能读取设置独立且可写的上述三个 XDG 目录，避免全局 OpenCode 日志无权限造成
`agent_dependency_unavailable`。本地中英文上传、延迟订阅及完整生产预览与开发服务器旅程已通过；
Linux CI 和要求的 Node 24.22.1 环境仍需单独验证。

## Canvas created-node undo and workspace autosave

`tests/browser/canvas/created_node_focus.mjs` reads a `canvas_item` revision for
the affected node and then submits `history.undo`. The browser workspace also
persists canvas changes on a debounced autosave. When that save advances the
item revision between the read and POST, the server rejects the stale supplied
`expectedVersions` with `revision_conflict` even though the history operation is
valid. `tests/browser/support/workspaceCommand.mjs` waits for the saved
workspace state before reading, retries only a rejected receipt whose issues
all name `revision_conflict` for the requested canvas item with a freshly read
revision, and fails on other issues or exhausted bounded attempts; product
history and save rules stay unchanged. `tests/browser/canvas/created_node_focus_retry.mjs`
uses the isolated fixture API, Vite and Chromium to advance the item revision
deterministically between GET and POST, checks that a stale one-shot undo
receives `revision_conflict`, and verifies one retried undo applies while
retaining viewport, selection and assistant focus.

`created_node_focus.mjs` 先用受影响节点的 `canvas_item` revision 提交
`history.undo`，而画布工作区的防抖自动保存可能在读取与提交之间推进该
revision，导致服务端拒绝过期的 `expectedVersions` 并返回
`revision_conflict`，即使历史操作本身有效。测试辅助模块先等待工作区保存
状态，仅在 receipt 为 `rejected` 且全部 issue 都是请求节点的
`revision_conflict` 时读取新 revision 做有限重试；其它问题或重试耗尽直接
失败，不改变产品历史或保存规则。确定性浏览器回归在真实隔离 API、Vite 与
Chromium 中于 GET 与 POST 之间推进 revision，验证第一次过期的一次性 undo
返回 `revision_conflict`，重试后的单次 undo 成功，且视口、选择与助手焦点
保持不变。

## Canvas pointer tests at reduced zoom

The toolbar top-bar test timed out on both main and PR #689 at 50% zoom. The center of the fixture node was behind the left rail, so the drag pressed Add Text. Use an exposed point on the node and check its hit target before sending pointer input. [Main run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47344640055/job/145081431931) · [PR run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47378835105/job/145201585744)

## Python shard inventory after adding a test module

The core shard failed on both main and PR #698 because the Ark availability test was missing from the shard manifest. Register each new test module in one shard and run the existing inventory test. [Main run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47460479983/job/145484772476) · [PR run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47484854000/job/145564214390)

## Markdown resize after history replay / Markdown 尺寸历史回放

[Issue #776](https://github.com/ThinkFlowLab/OpenDirector/issues/776) tracks intermittent rollback-size assertions in Nightly and Release checks. A controlled delay of the browser's snapshot refresh after redo reproduced the outside-release timeout while the server already had the resized dimensions. Before taking a new grip position, wait for the persisted size, the rendered node size and the history control to become available. Retain the cancellation no-write assertions and the single-write outside-release assertion. The controlled reproduction does not establish a production rollback defect or explain every earlier cancellation failure.

[Issue #776](https://github.com/ThinkFlowLab/OpenDirector/issues/776) 记录了 Nightly 与 Release checks 中偶发的尺寸回退断言。受控延迟重做后的浏览器快照刷新，在服务端已保存新尺寸时复现了拖出手柄后释放的等待超时。重新获取手柄位置前，同时确认持久化尺寸、画布渲染尺寸及历史操作控件可用。保留取消不写入和拖出手柄释放仅写入一次的断言。这一复现不能证明产品存在尺寸回退缺陷，也不能解释此前所有取消失败。

## Running generation and assistant drafts

PR #741's auxiliary-panels browser test saw the generation job become
`running` before the fixture provider reached its closed gate. The assistant
draft then overlapped a generation checkpoint and got a 409. Wait for the
provider fixture to observe the exact job ID before typing or sending the
draft. Keep the generation active for the panel assertions.
[Assistant browser job](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47893226604/job/146889453128)

## Detached browser process cleanup on POSIX

PR #741's frontend lane sampled an orphan just after its process group was
signaled. `ps` still showed it runnable. Allow a bounded interval for the
process to disappear or become a zombie and fail if it remains runnable.
[Frontend job](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47893226604/job/146889452880)

## Packaged runtime dependency resolution

A Windows installer rerun and the independent Linux wheel check resolved FastAPI 0.165.1 with OpenTelemetry API 1.46.0. FastAPI passed positional arguments that the newer logging API accepts only as keywords, so HTTP requests returned 500. The wheel declares the compatible OpenTelemetry range until FastAPI supports the new API. Desktop packaging also constrains wheel dependencies to the repository lock. Verify fresh wheel installation and both desktop builds when changing these constraints. [Windows run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47382086691/job/145228863573) · [Linux run](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47389658023/job/145239847848)

## Browser assertions for canonical project URLs

The [main run after #745 and #741](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47975147025)
failed in bilingual defaults, first-run setup, and the example picker.
These journeys expected the root URL after a project opened. Verify the
canonical `/projects/<id>` path against the actual opened project. The
onboarding and example journeys also verify that the source query
parameter survives when setup is dismissed.
In the assistant-session replay, history was closed after a click while
the active draft was still loading. Wait for the draft to reappear after
reload before opening history and checking the persisted inactive title.

## CLI transport in generation checks / 生成检查的 CLI 传输方式

[PR #750](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47989003013) exposed two assumptions about the old default HTTP address. Set an explicit test URL when a fixture replaces the HTTP transport. For the Agent CLI, run the wait command from the accepted receipt in a workspace with no HTTP discovery entry and verify the persisted job completes.

[PR #750](https://github.com/ThinkFlowLab/OpenDirector/actions/runs/47989003013) 暴露了对旧版默认 HTTP 地址的两处依赖。替换 HTTP 传输层的夹具应显式配置测试地址。Agent CLI 测试应在无 HTTP 服务发现记录的工作区运行回执里的等待命令，并核对持久化的任务状态。

## CodeQL findings in a successful run / 扫描成功时的 CodeQL 告警

A successful analysis means GitHub processed the results. Also check the open alerts on the PR merge ref. [PR #750](https://github.com/ThinkFlowLab/OpenDirector/pull/750) had two exception exposure alerts in legacy migration detection while the workflow was green. Return codes from a fixed catalog and test both the top-level failure and the issues reported for individual projects.

分析成功表示 GitHub 已处理扫描结果。还要检查 PR 合并引用上仍开启的告警。[PR #750](https://github.com/ThinkFlowLab/OpenDirector/pull/750) 的迁移检测接口在工作流通过时仍有两条异常信息暴露告警。接口应从固定目录返回错误代码，并测试检测整体失败与单个工程问题这两条路径。

## 历史注记

- 2026-11-07 前，Release checks 为单 job 顺序执行：Python 套件失败会静默跳过后续的契约检查、生产构建、wheel 验证与浏览器阶段（#158 之前，run 42224427798 印证）。现各步骤独立运行，失败不再互相掩盖。
- Release checks 现为可复用工作流 [`release-checks.yml`](../../.github/workflows/release-checks.yml)，由 [`ci.yml`](../../.github/workflows/ci.yml) 与 nightly 共用；修改检查内容时两处入口自动一致。
