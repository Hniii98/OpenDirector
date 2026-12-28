# 技能库契约

[English](skill-library.md)

全局技能库与单个工程解耦，用于保存可复用的技能。它在现有全局素材库、主体库和音色库旁提供三层发现/导入来源、不可变用户版本、只读预检与导出、幂等管理操作以及独立的应用级存储。

服务实现在 `packages/core/src/opendirector/application/library/skill_library.py`，领域契约在 `packages/core/src/opendirector/domain/creation/library_skills.py`，存储适配器在 `packages/core/src/opendirector/infrastructure/skill_library_store.py`，HTTP 路由在 `apps/api/src/opendirector_api/skills.py`。应用层通过 `ports/gateway.py` 声明的 `skill_library` 端口访问存储，不直接 import infrastructure。生成的契约产物为 `apps/web/src/contracts/creation.schema.json` 与 `apps/web/src/contracts/generated.ts`。

## 来源与优先级

| 来源 | 位置 | 编辑能力 |
| --- | --- | --- |
| `builtin` | 随程序发布的 `packages/agent/skills/`（或安装后的内置资源目录） | 只读 |
| `user` | 应用级技能库存储中的条目 | 导入、更新、复制、导出、删除 |
| `project` | 来自工程目录 `<project>/.opendirector/skills/`（`layer=project`）与仓库数据目录 `<repository>/.opendirector/skills/`（`layer=workspace`）的覆盖层 | 只读发现 |

生效优先级为 `project > workspace > user > builtin`。多个层出现相同规范名称时，只有最高优先级的条目进入生效列表；低层条目不在生效列表中重复出现，并通过 `shadowedSources` 与 `shadowedLayers` 标明被覆盖来源。API 以 `source=project` 暴露两种只读工程层，用 `layer` 区分工程目录与工作区目录。只读发现完全由 Python 完成，不依赖 `opencode`、`pi`、CLI 可执行文件或子进程。

列表查询 `source=all` 在未提供工程上下文时返回 `builtin` 与 `user`；提供 `projectId` 时同时合并工程层与工作区层。`source=project` 必须携带 `projectId`，缺失时拒绝请求；`projectId` 指向不存在的工程时仍返回工作区层，不包含工程专属条目。只读条目使用由层、工程标识与规范名称派生的稳定 UUIDv5 身份；用户条目使用持久化的 UUIDv4 身份。

## 只读层与用户文档限制

只读的 `builtin` 与 `project`/`workspace` 条目保留完整资源树，包括 `.py` 脚本、`.yaml` 配置和大 JSON 文件。下面的导入限制仅适用于单文本与 ZIP 形式的用户可移植文档。列表通过路径扫描与 stat 发现条目，仅解析 `SKILL.md` 元数据用于去重、搜索、排序、分页与名称检查，不读取技能库 blob 存储。只有当前返回页或显式请求的只读条目才会以与详情相同的规范化方式物化文档指纹与摘要，因此列表摘要与详情及导出指纹保持一致。元数据与已物化指纹使用有界 LRU 缓存（256 项），按源文件签名缓存且不保留资源正文；源文件变化会使缓存条目和列表游标一并失效。按标识查找、内置名称检查与遮挡来源计算同样只扫描元数据，不加载无关资源树。每次只读根扫描都会捕获完整目录树快照（相对路径、设备/节点/模式、大小、mtime_ns、ctime_ns 与目录项），并在读取全部技能元数据后复核整棵根树；扫描期间任何技能目录或文件的新增、删除、变化或改名都会触发整次根扫描在有界重试预算内从头重来，绝不返回部分或混合视图。元数据读取、页指纹计算与完整物化会在读取后校验绑定的快照；完整物化还会在读取前校验，并复核由名称派生的身份与解析元数据。只读源在操作期间发生变化时，服务会在同一有界预算内从新快照重试：列表会重新扫描、重建视图并重新校验游标（视图变化后旧游标返回 `skill_cursor_stale`），预检匹配来自根级校验后的快照，详情/导出/复制会按请求标识重新解析，因此改名后的旧标识返回 `skill_not_found` 而不是新内容。持续变化返回受控错误 `skill_source_stale`，不会提交混合的文档/资源快照。

即使只读条目包含用户导入规则不接受的大文件或扩展名，仍可被查看。复制或导出只读资源树时会校验转换后的规范化文档及全部资源是否都能落在用户文档规则内；任何资源无法表示时返回受控错误 `skill_export_unsupported`，不会静默丢弃文件。只读层资源路径超过契约 512 字符上限时，详情、复制与导出同样返回受控错误，生效列表仍可正常列举。

## 用户文档解析与校验

用户输入可以是单个 UTF-8 文本（带 YAML frontmatter 与正文的 `SKILL.md` 内容），或 ZIP 压缩包；ZIP 根目录必须只有一个 `SKILL.md`，可以位于单一嵌套根目录下，并包含相对路径资源。

| 规则 | 限制 / 行为 |
| --- | --- |
| 原始输入 | 单文本或 ZIP 不超过 2 MiB |
| ZIP 项数 | 含目录项在内不超过 64 项 |
| 资源数量 | 除 `SKILL.md` 外不超过 32 个资源 |
| 入口与单文本 | 规范化后的 `SKILL.md` 不超过 64 KiB |
| 单资源大小 | 每个规范化资源不超过 64 KiB；资源路径不超过 512 字符 |
| 规范化总量 | `SKILL.md` 与全部资源合计不超过 256 KiB |
| 资源扩展名 | 仅允许大小写不敏感的 `.md`、`.txt`、`.json`、`.csv` |
| 文本规范化 | 支持带可选 BOM 的 UTF-8；CRLF 与 CR 统一规范化为 LF |
| 路径 | 仅允许相对 POSIX 路径；拒绝空路径、绝对路径、盘符、反斜杠、NUL、控制字符、`..`/越界路径、符号链接、特殊文件项以及重复或大小写/NFC 冲突路径 |
| YAML 元数据 | 按数据解析；拒绝缺失 `name`/`description`/正文、重复键、非字符串键、别名、锚点、显式标签、非有限数值、嵌套超过 16 层、语法树超过 2048 节点、每层对象超过 128 字段或每层数组超过 256 项 |
| 名称身份 | 规范名称为 `NFC(name.strip())`；唯一键为 `NFC(name.strip()).casefold()` |
| 元数据 | `requiredTools` 仅作为元数据保存与展示，不授予任何能力授权；额外 frontmatter 字段原样保留 |
| 文档指纹 | 按排序后的规范化文件路径与内容摘要计算的确定性 SHA-256（`sha256:<hex>`） |

损坏或不支持的 ZIP 流（包括损坏的 deflate 数据、截断归档、不支持的压缩方式或 ZIP 版本）返回 `skill_format_invalid`。用户单文本/ZIP 中超长资源路径同样返回 `skill_format_invalid`。错误消息不回显上传的文档正文。

预检（`POST /api/library/skills/preview`）执行相同解析但不写入存储、索引、blob 或 operation 回执。它返回规范化元数据、规范化文档、资源清单、文档指纹、跨层同名匹配项（并标明生效项）以及可选的目标用户技能信息。

## 独立存储

技能库使用独立的应用级存储 `<state_dir>/skill-library/`（通常为 `<repository>/.opendirector/skill-library/`）：

```text
<state_dir>/skill-library/
  index.json
  blobs/<sha256>
  skill-library.lock
```

技能库绝不写入 `library/blobs/`。既有素材库清理只检查自身索引引用的素材 blob，因此素材回收站清空与技能删除互不影响。blob 按 SHA-256 内容寻址；每次读取 blob 都校验实际字节与请求的 SHA-256，缺失返回 `skill_blob_missing`，内容不符返回 `skill_blob_corrupt`。

`index.json` 是唯一的原子提交文档，保存全部用户条目、不可变版本清单与持久 operation 回执。写入使用临时文件、`fsync` 与原子替换，并在读检查写事务外使用跨线程与跨进程文件锁。索引替换成功后若后续目录 `fsync` 失败，已提交索引及其新 blob 保持一致，不会删除已提交条目引用的 blob；替换前的失败只清理尚未被引用的新建 blob。

读取已存在的 `index.json` 会在进入业务前严格校验：根对象必须恰好包含 `version`、`revision`、`entries`、`operations`，其中 `version` 必须为严格整数 `1`，`revision` 必须为严格正整数。所有持久化的条目、版本、元数据、资源、operation 回执及嵌套摘要字段都必须存在且满足类型与取值约束；字段缺失、未知字段、布尔/浮点版本、非法 operation 回执或不支持的格式统一返回 `skill_storage_corrupt`，且不改写原文件字节。索引文件不存在仍表示空的新存储。

## 版本、命名与删除

每个用户技能从 1 开始拥有连续的不可变版本号。导入新名称创建版本 1。显式更新必须提供 `skillId` 与等于当前最新版本的 `expectedVersion`，追加新版本并保留所有旧版本文档、资源、指纹与元数据。旧版本可通过显式 `?version=` 继续读取与导出。

更新不能改变规范名称（`skill_name_changed`），异名必须另行导入新技能。新导入不能静默覆盖已存在的同名活动用户技能（`skill_name_conflict`），也不能占用已有内置技能名称（`skill_builtin_name_conflict`）。过期版本的更新或删除返回 `skill_version_conflict`。对内置或工程只读条目的更新/删除返回 `skill_read_only`。

删除只把条目标记为已删除并移出活动目录，不删除版本和 blob。删除后不带版本的详情返回 `skill_not_found`；固定版本仍可读取和导出，供已接受运行记录使用，但已删除身份不能更新，也不能用于接受新运行。随后同名可以重新导入为具有新标识的新条目。

## 幂等与并发

所有写操作都携带客户端 `operationId`。成功写入的完整响应回执与条目/版本变更在同一个原子索引提交中落盘。相同 `operationId` 与相同请求重放返回原始回执，即使之后发生更新、复制、删除或服务重启也保持成立。同一 `operationId` 携带不同请求内容返回 `skill_operation_conflict`。校验失败或被拒绝的写入不占用 operation ID。

事务仅在索引实际发生变化时才发布并 `fsync` `index.json`；重放已有回执或被拒绝的请求不会写入或 `fsync` 存储。并发同名导入由文件锁与进程内锁保护事务，同一名称只会有一个活动条目成功创建。并发的相同 `operationId` 请求重放同一已提交回执，不同请求并发时明确冲突，不丢失更新。

## HTTP API

所有路由沿用 `/api/*` 的本机/回环主机校验、跨站 Origin 拒绝、`X-OpenDirector-Request: 1` 要求、CSRF 约定与双语错误呈现。所有技能路由及技能错误响应都设置 `Cache-Control: no-store`。

| 方法与路径 | 契约 |
| --- | --- |
| `GET /api/library/skills` | 查询参数 `source=all\|builtin\|user\|project`、`search`、`projectId?`、`limit`（1–200，默认 50）、`cursor?`。返回按 `name.casefold()` 再按 ID 排序的生效条目及不透明 `nextCursor`。游标包含由条目身份、版本或只读源签名、遮挡关系与查询条件构成的视图指纹，目录或只读源变化后返回 `skill_cursor_stale` |
| `GET /api/library/skills/{skill_id}?version=` | 返回元数据、规范化文档、资源内容、指纹、版本列表与遮挡来源；可选 `projectId` 辅助工程层查找 |
| `POST /api/library/skills/preview` | 只读预检。JSON 字段 `content`、`encoding=utf8\|base64`、`format=auto\|text\|zip`，可选 `projectId`/`skillId`；也支持原始文档请求体配合查询参数 |
| `POST /api/library/skills/import` | 创建或显式更新。JSON 字段包含 `operationId`、文档字段以及可选 `skillId`、`expectedVersion`；也支持原始文档请求体配合查询参数 `operationId`、`skillId`、`expectedVersion`、`format` |
| `POST /api/library/skills/{skill_id}/copy` | 将活动技能复制为指定新 `name` 的新用户条目；必须携带 `operationId`，支持 JSON 或查询参数 |
| `DELETE /api/library/skills/{skill_id}` | 删除活动用户条目；通过 JSON 请求体或查询参数提供 `operationId` 与 `expectedVersion` |
| `GET /api/library/skills/{skill_id}/export?version=` | 返回 `application/zip`，根目录为 `SKILL.md` 加相对路径资源，并在附件文件名中包含 `<技能名称>.zip`（非 ASCII 名称按 RFC 5987 编码）。压缩包不注入宿主 ID、来源、内部版本或本机路径；重新导入后规范化文档指纹保持一致 |

请求体在 JSON 解码或文档解析前拒绝超限：原始文档请求体或 `Content-Length` 超过 2 MiB 时立即返回 `skill_too_large`（413）；JSON 包装请求体在解析前限制为 3 MiB。深层嵌套 JSON 触发递归限制时返回 `invalid_input`（422），不会产生内部错误。

### 错误码

稳定错误码统一使用小写 snake_case，并提供中文与英文（`ENGLISH_BY_CODE`）消息。主要错误码如下：

| 错误码 | 含义 |
| --- | --- |
| `skill_not_found` | 不存在活动技能或指定身份 |
| `skill_version_not_found` | 指定固定版本不存在 |
| `skill_version_conflict` | 乐观并发 `expectedVersion` 与最新版本不一致 |
| `skill_name_conflict` | 其他活动用户技能占用同一规范名称 |
| `skill_name_changed` | 更新尝试改变规范名称 |
| `skill_builtin_name_conflict` | 内置技能已使用该名称 |
| `skill_read_only` | 尝试更新或删除内置/工程只读技能 |
| `skill_format_invalid` | 文本、YAML、ZIP、路径或容器结构非法 |
| `skill_too_large` | 输入、请求体、项数、资源数或规范化大小超过限制 |
| `skill_cursor_stale` | 游标格式错误或列表视图已变化 |
| `skill_source_stale` | 只读技能源文件在有界快照重试期间持续变化 |
| `skill_operation_conflict` | `operationId` 被用于不同请求内容 |
| `skill_storage_corrupt` | 已存在索引损坏、不完整或格式未知；原文件字节保持不变 |
| `skill_blob_missing` / `skill_blob_corrupt` | 存储 blob 缺失或 SHA-256 校验失败 |
| `skill_export_unsupported` | 只读资源树或路径无法在不丢失内容的前提下表示为可移植用户技能 |
| `skill_project_required` | 工程层查询缺少 `projectId` |
