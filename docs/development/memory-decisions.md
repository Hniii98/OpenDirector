# 项目记忆决策记录（RFC #579 D3–D6）

本文记录 RFC #579「待确认」项的处理状态、已落地证据与仍需产品/标定决定的问题。实现契约见 [项目记忆 Sidecar](agent-memory.md)，基线见 #579。

## 状态总览

| 项 | 当前处理 | 状态 |
| --- | --- | --- |
| D3 触发与保留 | 保留临时参数，等待真实长任务标定后再定值；当前仓库尚无真实 provider 标定记录，不预设阈值结论 | 未收口 |
| D4 后台预写摘要 | 默认关闭；开启需单独设计与审批，代码与测试证据随后续压缩实现核对 | 待实现验证 |
| D5 100 对话上限 | 既有删除/归档能力已覆盖，不需要新增实现 | 已解决 |
| D6 每人一线程 | 需要产品决定并补充用户身份/权限模型，不进入本轮 RFC 实施 | 待产品决定 |

## D5：100 对话上限（已解决）

结论：不再需要为 100 对话上限单独实现「删除、移出主文件归档或提示清理」。旧的硬上限已在 `[feat] assistant: rename and delete conversations (#723)`（`ecd6b79d91`）移除；会话列表不再在 100 条处拒绝新建。既有回归 `check_empty_current_session_can_be_reused_when_history_is_full`（[test_assistant_conversations.py](../../tests/python/agent/test_assistant_conversations.py)）验证 100 条后复用空会话，并允许创建第 101 条。

现有删除与会话沉降链路：

- `DELETE /projects/{project_id}/agent/conversations/{conversation_id}`（[agent.py](../../apps/api/src/opendirector_api/agent.py#L1459)）先停止正在生成的运行、取消排队消息，再进入 `Conversations.delete`（[agent.py](../../apps/api/src/opendirector_api/agent.py#L775)）。删除会拒绝正在删除的会话上的新消息，会话本身从 index 删除后提升保留会话或为最后一个会话建立空替换；harness session 目录清理与 `memory/.lock` 内的 journal/游标移除是 best-effort，不保证全部清理成功：未能清理的 harness session 目录通过响应中的 `cleanupPending` 返回以便稍后重试，memory journal 移除异常只记录日志而不使删除失败；工程级 records 保留，`off` 模式不触碰 sidecar。
- 会话存储 v3 将归档、草稿与消息 stream 分开，删除通过 journal 同步归档目标并支持失败恢复；`ConversationIndex.settle_streaming`（[conversations.py](../../packages/core/src/opendirector/agent/conversations.py#L1390)）在读取/删除路径把遗留的 `streaming` 回复沉降为 `interrupted`，避免删除后留下永远流式状态。
- 删除/抑制后的记忆 tombstone 回归覆盖在 `tests/python/agent/test_memory_render.py` 与 `tests/python/agent/test_memory_api.py` 中；G2 删除/抑制/素材删除与级联 tombstone 的规范门禁为 `scripts/check_memory_safety_gates.py` 与 `tests/python/agent/test_memory_safety_gates.py`（见 [agent-memory.md](agent-memory.md)）；会话删除与存储恢复的既有回归包括 `test_delete_an_archived_conversation_keeps_the_active_one`、`test_delete_a_generating_conversation_stops_the_run_first`、`check_delete_the_last_conversation_starts_a_fresh_one`、`test_deleting_a_conversation_keeps_its_traces_and_project_assets`、`check_memory_conversation_delete_removes_journal_and_state_cursor`、`test_delete_syncs_archive_target_before_journal_removal`、`test_crash_during_delete_restores_archived_conversation`、`test_a_busy_harness_directory_is_reported_and_retried`（`tests/python/agent/test_assistant_conversations.py`、`tests/python/agent/test_conversation_storage_v3.py`）。

因此 D5 以删除路径和现有测试为证据关闭；后续若产品要求「自动归档旧会话」或「列表分页/清理提示」，属于新的 UI/产品需求，不是本 RFC 的未实现项。

## D6：每人一线程（待产品决定）

这是产品决策，不是 RFC #579 的实施缺口；本轮不实现，也不影响选择器、压缩或记忆门禁的合并。产品未决定前保持现有「会话按工程共享」的行为。

### 现状约束与证据

- **会话属于工程，而不是人。** `ConversationIndex` 默认会话 id 由工程 id 派生（`uuid5(project_id, 'assistant')`，[conversations.py](../../packages/core/src/opendirector/agent/conversations.py#L395)），`activeId`、命名会话与历史消息都存放在工程目录的会话存储中。
- **草稿按客户端分区，但消息历史共享。** 存储 v3 将草稿写到按 `clientId` 分区的文件（`_draft_path`，[conversations.py](../../packages/core/src/opendirector/agent/conversations.py#L423)）；会话与消息没有经过认证的用户所有权维度。
- **记忆按工程存与查。** `MemoryRecord.projectId`、记录 id 与 sidecar 目录都以工程为边界，`scope` 当前只有 `project`；证据引用 `conversationId`，不记录用户。即使会话按人拆分，只要抽取结果仍写入工程级 active 记录，其他协作者仍可检索到该内容。
- **协作当前是串行编辑。** 同一工程同时只有一个编辑者（`take_edit_ownership`，[local_projects.py](../../packages/core/src/opendirector/infrastructure/local_projects.py#L564)），其他会话自动转 preview；本地/LAN 入口目前没有多用户账号身份。没有稳定用户身份时无法定义「每人」的 owner。

### 需要产品回答的问题

1. **目标场景**：要解决的是个人偏好与私人对话隔离，还是多人共享工程时区分各自的任务线程？是否允许同一工程内同时存在私有线程与共享线程？
2. **身份来源**：用户身份来自桌面本地账户、LAN 具名用户、云端账号还是仅浏览器 session？没有可验证身份前，按 session 分线程是否足够，是否接受换设备后无法归属？
3. **隐私与可见性**：私人线程的消息、工具轨迹、引用的素材和从中抽取的记忆，哪些对其他协作者可见？项目级 active 记忆是否会被扩散？删除、导出、审计与保留策略按人还是按工程？
4. **检索范围**：从个人线程抽取的记忆是仅本人可检索，还是可提升为工程共享记忆？跨用户引用/证据展示如何处理？选择器上下文预算和记忆注入需要按用户过滤而不是仅按工程过滤。
5. **会话归属与生命周期**：创建、重命名、删除、转移、成员移除后的会话归属；现有 `activeId`、按客户端草稿和默认 id 迁移如何处理；旧工程级会话视为共享历史还是归属某个默认用户？
6. **协作后果**：只有按人会话而 L3/L4 工程写入仍串行时，多人会误以为可以并行创作；是否同时需要消息作者、并发轮次约束、编辑锁/合并与通知？若只做私人对话隔离，是否明确说明项目状态仍按单一编辑者协作？

### 备选方向（尚未选择）

- **A. 保持工程级线程（现状，默认）**：不改 schema、API、权限和记忆范围；继续用命名会话/删除管理历史。适用于没有多用户身份与隐私要求的情况。
- **B. 每人私有线程 + 工程共享状态**：需要先有身份与权限模型，将会话 owner、消息可见性、私有/共享记忆范围、按用户检索过滤、删除与迁移纳入存储/API/UI 契约；不能只给 `conversationId` 加用户后缀。
- **C. 共享线程加作者标识**：允许同一共享线程内区分作者并协作，但需要消息作者、并发/流式冲突控制、编辑权与通知；与「每人一线程」是不同产品方向。

### 决定前的门槛

若产品选择 B 或 C，至少需要补充：用户身份与认证边界、隐私/保留政策、记忆的用户维度与检索规则、迁移和旧工程兼容方案、并发协作的编辑契约，以及对应验收测试。缺少这些输入时不在 #579 范围内实现 D6。
