# API Reference

后端 API 前缀为 `/api/v1`。浏览器登录后使用 `Secure + HttpOnly + SameSite=Lax` 的认证 Cookie，并在所有请求中设置 `credentials: include`；非安全方法还必须把可读 CSRF Cookie 的值放入 `X-CSRF-Token` 请求头。`Authorization: Bearer <token>` 仅作为 CLI 和兼容服务客户端的认证方式保留。

交互式 OpenAPI 文档可在后端启动后访问 `http://localhost:8000/docs`。本文记录当前代码中的路由、权限边界和关键字段，便于前端接入和验收。

## 认证

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `POST` | `/auth/login` | 公开 | OAuth2 password form 登录，字段为 `username` 和 `password` |
| `GET` | `/auth/me` | 已登录 | 返回当前用户；包含 `is_demo` 和可空 `demo_session_expires_at` |
| `GET` | `/auth/me/budget` | 已登录 | 返回用户日额度、已用、预留、debt、比例、状态和北京时间 `reset_at` |
| `GET/PUT` | `/users/me/preferences` | 已登录 | 读取或保存个人 `always_show_handling`；Demo 按 sid 保存 |

`POST /auth/login` 同时设置认证 Cookie 和 CSRF Cookie。响应体为 CLI/兼容客户端保留 token；浏览器不读取或持久化 `access_token`：

```json
{
  "access_token": "...",
  "token_type": "bearer",
  "csrf_token": "..."
}
```

JWT 强制校验 `exp`、`iat`、`iss`、`aud`、`ver` 和 `jti`；密码重置递增 `token_version`，旧 token 立即失效。普通用户使用标准 JWT 有效期。`is_demo=true` 的用户每次登录都会获得额外随机 `sid`，有效期由 `DEMO_SESSION_EXPIRE_MINUTES` 控制；缺少 sid、sid 不匹配或过期 token 都不能访问该会话的临时数据。登录保护按账号和 IP 分别计数，超限返回 `429 login_rate_limited` 与 `Retry-After`。

## 用户管理

用户管理接口仅 `admin` 可用。

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET` | `/users` | 用户列表 |
| `POST` | `/users` | 创建用户 |
| `PATCH` | `/users/{user_id}` | 修改 `display_name`、`role`、`is_active` |
| `PUT` | `/users/{user_id}/budget` | 设置 nullable `daily_budget_override`；`null` 恢复默认，`0` 暂停 |
| `POST` | `/users/{user_id}/reset-password` | 重置密码 |
| `PATCH` | `/users/{user_id}/deactivate` | 停用用户 |

角色只允许 `admin` 和 `user`；Demo 使用 `is_demo` 标记，不新增角色。系统会阻止降权或停用最后一个启用中的 admin，Demo 用户不能访问 admin API。

创建用户和重置密码统一要求 12–128 字符；违规请求返回 HTTP 422。无效登录返回 `detail: {"code":"invalid_credentials","message":"邮箱或密码错误。"}`，管理员权限不足返回 `admin_required`，最后一个启用管理员不可降权或停用并返回 `last_active_admin_required`。

## 知识库与权限

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/knowledge-bases` | 已登录 | admin 返回全部 KB，普通用户返回已授权 KB；支持 `q`、`workspace_id`、`status`、`limit`、`offset` |
| `POST` | `/knowledge-bases` | 已登录 | 创建 KB，创建者自动获得 `owner` |
| `GET` | `/knowledge-bases/{kb_id}` | `read` | 获取 KB |
| `PATCH` | `/knowledge-bases/{kb_id}` | `write` / `owner` | 修改 KB；`publish_policy` 与 `redaction_allowlist` 仅 `owner` 可改且记审计 |
| `POST` | `/knowledge-bases/{kb_id}/reparse-all` | `owner` | 为每份在用文档创建重新解析任务（最多 200 份），返回 `{queued, skipped, job_ids}` |
| `DELETE` | `/knowledge-bases/{kb_id}` | `owner` | 删除 KB 及相关数据 |
| `GET` | `/knowledge-bases/{kb_id}/permissions` | `owner` | 查看授权列表 |
| `POST` | `/knowledge-bases/{kb_id}/permissions` | `owner` | 授权或更新权限；目标用户必须已是 Workspace 成员 |
| `DELETE` | `/knowledge-bases/{kb_id}/permissions/{user_id}` | `owner` | 撤销权限 |

权限级别为 `read`、`write`、`owner`。admin 角色绕过 KB 权限限制。系统会阻止移除或降级最后一个 owner。

Demo 用户只能读取 bootstrap 创建的 VPN 知识库和种子工作区。服务端会强制校验 canonical scope；即使额外权限记录残留，也不会允许访问普通 KB。创建、修改、删除知识库以及权限管理均返回 HTTP `403 demo_capability_denied`；不能把 `is_demo` 当成绕过普通权限校验的角色。

知识库响应包含 `workspace_name`、`document_count`、`current_user_permission`、`enabled_tools`、`can_manage_members`、`publish_policy` 和 `updated_at`。`enabled_tools` 可包含 `retrieval_debug`、`evaluation`、`graph`；同名知识库可通过工作区与更新时间稳定区分。

`redaction_allowlist` 是 `{email_domains, ip_cidrs, phone_numbers, service_accounts}`，每类最多 100 项，服务端规范化（域名小写去 `@`、网段取网络地址、电话只留数字）后保存；非法条目返回 `422 invalid_redaction_allowlist`，`field` 指出哪一类，不回显条目。只有 owner 与平台管理员在响应里看到白名单，其他成员得到空对象。修改只对之后解析的版本生效，可用 `reparse-all` 让在用文档按新白名单重新解析。平台默认白名单在 `PUT /admin/settings` 的同名字段里维护，与知识库白名单取并集。

`publish_policy` 决定索引完成的版本何时对用户生效：`auto`（默认）索引完成即原子晋升为当前版本；`review` 时版本停在 `publish_status=pending`，普通检索继续使用旧的当前版本，直到 owner 通过 `publish` 接口发布或退回。策略切换只影响之后完成索引的版本，不回溯已发布内容。

目标用户不属于知识库所在 Workspace 时，授权接口返回 HTTP `409`，错误码为 `workspace_membership_required`。撤销 KB 权限不会移除 Workspace 成员身份。

创建 KB 请求：

```json
{
  "name": "企业制度",
  "description": "内部制度知识库",
  "embedding_model": "dev-embedding"
}
```

授权请求：

```json
{
  "user_id": "00000000-0000-0000-0000-000000000000",
  "level": "read"
}
```

## 文档与解析

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `POST` | `/knowledge-bases/{kb_id}/documents` | `write` / `owner` | 上传文档，`multipart/form-data` 字段为 `file` |
| `GET` | `/knowledge-bases/{kb_id}/documents` | `read` | 文档列表 |
| `GET` | `/documents/{document_id}` | `read` | 文档详情 |
| `PATCH` | `/documents/{document_id}` | `write` / `owner` | 重命名文档，Body 为 `{"filename":"企业制度.md"}`；不得修改扩展名 |
| `PATCH` | `/documents/{document_id}/applicability` | `owner` | 设置业务适用期与替代关系（I-07），只改传入字段，`null` 清空；见下方“文档适用期” |
| `GET` | `/documents/{document_id}/versions` | `read` | 版本列表；含 `publish_status`、`published_at` 与 `processing_summary`（分段参数、修正条数、派生来源），不含修正正文 |
| `POST` | `/documents/{document_id}/reindex` | `owner` | 基于当前版本重建索引；新版本继承文档最新版本的分段参数与修正 |
| `POST` | `/documents/{document_id}/reparse` | `owner` | 用指定 parser profile、可选的文档级分段参数与清洗规则重新解析，生成新候选 |
| `POST` | `/documents/{document_id}/corrections` | `owner` | 对某版本的片段提交就地修正，生成派生版本并重建索引 |
| `POST` | `/documents/{document_id}/cleaning-preview` | `owner` | 不落库地预览清洗规则对“重新解析”将处理的原文件的影响（现规则 vs 请求规则） |
| `GET` | `/documents/{document_id}/assets` | `read` | 衍生资产列表 |
| `GET` | `/documents/{document_id}/parse-preview` | `read` | 按 `seq` 分页返回版本的全部片段（完整 `content`、来源坐标）；`chunk_id` 定位到包含该片段的页 |
| `GET` | `/knowledge-bases/{kb_id}/document-review-queue` | `read` | 等待 owner 决定的版本：质量/脱敏复核（`review_status=pending`）与验收发布（`publish_status=pending`）共用一个队列 |
| `GET` | `/document-versions/{version_id}/quality-report` | `read` | 版本质量报告（含 `report.structure` 可定位的结构检查结果） |
| `POST` | `/document-versions/{version_id}/review` | `owner` | 候选版本复核（`approve` / `reject`），需 `Idempotency-Key` |
| `POST` | `/document-versions/{version_id}/publish` | `owner` | 已索引未发布版本的验收决定（`publish` / `reject`），需 `Idempotency-Key` |
| `POST` | `/document-versions/{version_id}/trial-retrieval` | `owner` + AI 消费权限 | 用样例问题对待验收版本做检索试问，只对本次调用生效 |
| `GET` | `/document-versions/{version_id}/original` | `owner` | 下载原件，记审计 |
| `DELETE` | `/documents/{document_id}` | `write` / `owner` | 删除文档及依赖数据 |

### 文档适用期（I-07）

技术版本只说明文件内容，不说明其中的规则今天是否适用。`DocumentOut` 新增 `effective_from`、`effective_until`（北京时间整天，首尾都算，`null` 表示不限）、`supersedes_document_id`（本文档替代的同知识库文档）、`applicability_note`（≤200 字，脱敏后保存）与计算字段 `applicability {status, effective_from, effective_until, superseded_by_document_id, note, possible_conflicts}`，`status` 为 `unspecified`（未设，行为同以前）/ `effective` / `not_yet_effective` / `expired` / `superseded`。

```json
{"effective_from": "2026-10-01", "supersedes_document_id": "00000000-0000-0000-0000-000000000001", "applicability_note": "2026 年版"}
```

- 普通检索（向量、关键词、同章节邻段、图谱）只使用今天在期内、且没有“已生效并有当前版本的后继”的文档；owner 对待验收版本的试问不受此限。
- 替代在后继生效当天起算；后继未生效前旧文档继续适用；后继一旦生效就永久替代，之后后继失效或又被替代都不会找回旧文档（恢复需清空 `supersedes_document_id`）。上传先后从不推断替代。
- 错误：`422 invalid_effective_period`（失效早于生效）、`supersedes_self`、`supersedes_not_in_knowledge_base`、`supersedes_cycle`、`invalid_applicability_field`；读/写权限用户 `403`。修改替代关系时服务端先锁知识库行再查环；每次修改记审计 `document.applicability`（前后值）。
- 检索结果因此依赖当天日期；评测可用 `business_date` 固定判断日（见“评测”）。
- 同一事项冲突提示（收尾批次）：`applicability.possible_conflicts [{document_id, filename}]` 列出同一知识库里**今天都在用**、文件名只差年份/版本标记（如 `报销制度2025.pdf` 与 `报销制度（2026修订）.pdf`、`v2`、`第二版`、`最新版`、`final`/`copy` 等独立词）、又没有替代关系的其他文档。以下不算同一事项：带序号的文件（`会议纪要1`、`会议纪要2`）、完整日期（`周报2026-09-01`、`20260901`、`2026年9月`）、年度（`2025年度预算` 与 `2026年度预算`）、嵌在编号或词里的数字和字母（`GB2019`、`IPv4`、`ISO 20000`、`copyright`），以及去掉标记后太短的名字（中文少于 3 字、其他少于 4 字符）。同一名字超过 6 份现行文档时视为系列文件，整组不提示。候选只按名字前缀在库内定向查找，不扫全库；全角字母写法的变体可能找不到（只是少一条提示）。这只是提示，不改变检索：两份仍都会被用于回答，直到 owner 设置替代关系。会话引用的 `possible_conflict_document_ids` 在同一条回答内做同样的标记（历史记录按今天的适用状态重新判断；已删除或已不适用的引用不参与）。

`reparse` 请求：

```json
{
  "parser_profile": "balanced",
  "chunk_max_tokens": 300,
  "chunk_overlap_tokens": 40,
  "remove_repeated_edges": true,
  "keep_hashes": ["<规范化块文本的 sha256>"]
}
```

`parser_profile` 可选 `auto`、`fast`、`balanced`、`high_accuracy`、`mineru_pipeline`、`mineru_vlm`。新上传版本记录平台设置的 `parser_profile`（未设置时取环境变量 `PARSER_PROFILE`，默认 `auto`）；`auto` 的本地路径以及 MinerU 不可用时的退路按 `balanced` 解析（标题层级、表格、多栏阅读顺序）。预扫描发现表格或多栏、解析结果却没有标题也没有表格时，版本记 `structure_not_extracted` 警告，不改变质量状态。其他格式继续使用各自原生解析器。`chunk_max_tokens`（64–4000）与 `chunk_overlap_tokens`（0–500 且不超过片段长度一半）为可选的文档级分段参数：省略则沿用该文档最新版本已有的参数，否则沿用全局默认；超出范围返回 `400 chunk_max_tokens_out_of_range` / `chunk_overlap_tokens_out_of_range`。参数保存在版本的 `processing_options.chunking` 上，随同名重传、重建索引和修正派生的版本继承；分段参数变化只会生成新的候选版本，绝不原地改写已发布内容。标题、块类型和表格分段边界仍优先于长度上限。

`remove_repeated_edges` 与 `keep_hashes` 为可选的文档级清洗规则，保存在 `processing_options.cleaning` 上，与分段参数一样随同名重传、重建索引和修正派生继承。当前唯一的清洗规则是“跨页重复的页眉/页脚移除”（同一段 4–160 字的规范化文本出现在至少两页且过半页面的页边）：`remove_repeated_edges=false` 关闭该规则；`keep_hashes` 列出即使命中规则也必须保留的块（键为该块规范化文本的 sha256，可从清洗预览或 `parse-preview.cleaning.removed_blocks` 取得，最多 200 个，格式错误返回 `400 invalid_keep_hash` / `too_many_keep_hashes`）。只发送其中一个字段时另一个沿用文档现有规则。表格、代码、图片等非文本块永远不会被该规则移除，页面也不会被清空。非默认清洗规则会进入 `parser_fingerprint`：规则变化只生成新候选、不复用旧片段，批准也随之重新绑定。

`cleaning-preview` 请求 `{"remove_repeated_edges": false, "keep_hashes": [], "parser_profile": "balanced"}`。三个字段都可省略：规则字段省略即沿用文档现有规则（与 `reparse` 完全相同的服务端合并，只发送开关不会丢掉已保留的块）；`parser_profile` 只接受原生配置 `fast`、`balanced`、`high_accuracy`，省略时用被解析版本自己的配置，`auto` 或 MinerU 版本回退为 `fast`。预览与 `reparse` 使用同一对来源：解析当前服务版本的原文件（无当前版本时为唯一上传件），规则取自文档最新版本（重新解析继承的那份），因此预览结果就是重新解析将得到的结果。服务端用原生解析器重新读取文件（不调用 MinerU、视觉或 embedding，不产生模型费用，不写任何版本或片段），分别按现有规则与请求规则计算清洗决定，返回：

```json
{
  "version_id": "...", "options_version_id": "...", "document_id": "...",
  "parser_name": "native_pdf", "parser_profile": "fast", "parser_mismatch": true,
  "current_options": {"remove_repeated_edges": true, "keep_hashes": []},
  "requested_options": {"remove_repeated_edges": true, "keep_hashes": ["…"]},
  "normalized_text_hash_now": "…", "normalized_text_hash_after": "…", "changed": true,
  "removed_now": 2, "removed_after": 0,
  "blocks": [{"hash": "…", "page": 1, "block_index": 0, "heading_path": "", "chars": 9, "snippet": "内部资料 请勿外传", "removed_now": true, "removed_after": false, "kept_by_owner": true}]
}
```

`blocks` 列出在现规则或请求规则下命中页边规则的全部块，包括 owner 已保留的（`removed_now=false`、`kept_by_owner=true`），因此保留也可以在预览里撤销。`snippet` 是整块脱敏后再截取的前 200 字，仅 owner 可见。`version_id` 是被解析文件所属的版本，`options_version_id` 是“现规则”所属的版本。`parser_mismatch=true` 表示预览使用的引擎或配置与该版本不同（例如版本由 MinerU 解析，或版本是 `auto` 路由），预览只是原生解析的近似。原文件不可读返回 `409 version_file_unavailable`，不支持的文件类型返回 `409 cleaning_preview_unsupported`，文件损坏无法解析返回 `409 cleaning_preview_failed`；同一进程最多并发两个预览解析。审计动作 `document.cleaning_preview` 只记录版本、规则、配置与计数。

`parse-preview` 查询参数：`version_id`（默认当前版本）、`offset`（默认 0）、`limit`（默认 50，最大 200）、`chunk_id`（与 `version_id` 互斥；未传 `offset` 时返回包含该片段的页）。响应包含 `offset`、`limit`、`has_more`、`chunk_count`、`version_no`、`is_current`、`index_status`、`review_status`、`publish_status`、`processing_options`、`corrections`（`applied` / `unapplied` 计数）、`cleaning`（清洗报告的位置信息：`removed_repeated_blocks`、`removed_pages`、`protected_pages`、`removed_blocks[{hash,page,block_index,heading_path,chars}]`、`kept_by_owner`、`options`，不含被移除的文本）与 `structure`（结构检查结果：`counts`、`truncated`、`findings[{code,page,block_index,heading_path,source_ref,char_start,char_end,detail,evidence,chunk_seq}]`，`evidence` 为 `loss`（内容丢失证据，影响质量状态）或 `hint`（仅供校对），`chunk_seq` 是包含该位置的片段序号，仅按页定位的发现为 `null`）；每个片段除 `snippet` 外还返回完整 `content`、`content_hash`、`char_start` / `char_end`、`token_count`、`bbox` 与 `corrected` 标记，以及自动路由摘要（实际引擎、质量状态、升级原因、复杂页和回退引擎）。`read` / `write` 用户只能预览当前版本、候选版本（`index_status=candidate`）和待验收版本（`publish_status=pending`）；其余非当前版本仅 `owner` 可预览。

结构检查（`structure-v1`）在清洗与脱敏之后、质量评分时对解析结果做确定性检查，每条发现都带页码、块序号、标题路径、`source_ref` 与规范化全文中的字符区间，只记录位置与机器可读的 `detail`，不记录原文。代码：`table_ragged_rows`（表格行与表头列数不一致，`detail.rows` 列出前 20 行；PDF 表格按提取器返回的原始行宽 `row_widths` 判断而不是补齐后的 markdown，docx 按单元格元数据，MinerU 的 HTML 表格按 `<tr>`/`<td>` 与 `colspan` 计数；对 markdown、纯文本这类“表格文本即原文”的来源，行短于表头是 GFM 允许的写法，不算发现，只有多出的列才记为提示）、`table_empty_header`、`table_row_count_mismatch`（解析器声明的行数多于正文行数）、`list_numbering_gap`（同一标题下同一编号序列跳号；`第N章`、`第N节`、`第N条`、`一、`、`（一）`、`1.` 或 `1、`、`1)`、`(1)`、圈号各自独立计数，所以“第三条”之后出现“第二章”、“3.”之后出现子项“1) 2)”都不是跳号；行首的“第十条规定…”这类引用、“3.5 万元”这类小数不计入）、`unbalanced_brackets`（括号/书名号/引号未闭合，代码块豁免）、`sentence_cut_off`（文本块以否定词、连接词、助词或逗号等悬空结尾）、`heading_depth_jump`（标题层级跳级）、`empty_page`（已知页数时整页无文字）。每条发现带 `evidence`：`loss` 表示内容丢失或错位的证据（提取来源的 `table_ragged_rows`、`table_row_count_mismatch` 与 `list_numbering_gap`），会作为质量警告让版本进入 `degraded`（需 owner 复核）；`hint` 只标记位置供校对，不改变质量状态。发现数记入 `quality_metrics.structure_findings`，最多保留 200 条（`truncated=true`）。已知局限：`fast` 与 `auto` 的原生路由不提取表格、也没有标题路径，编号序列按全文统计；“数值单位”类校验尚未实现。

`corrections` 请求：

```json
{
  "version_id": "00000000-0000-0000-0000-000000000000",
  "reason": "原文第 3 页写明报销上限为 2000 元",
  "items": [{"chunk_id": "…", "content": "报销上限为 2000 元。"}]
}
```

修正只能针对 `candidate` 或 `indexed` 的版本；片段必须属于该版本，与原文相同的项被忽略（全部相同返回 `409 no_changes`）。修正文本先经过与正文相同的脱敏，再以“原片段内容哈希 → 修正后内容”的形式写入新版本的 `processing_options.corrections`，并与文档最新版本已有的修正合并（对旧预览提交的修正不会丢掉更新版本已经带有的修正）。新版本以 `reindex` 任务重新解析：命中哈希的片段以修正文本入库、生成上下文与向量（`block_metadata.correction.applied=true`），未命中的记入 `parse_metadata.corrections.unapplied`，且只要存在未命中修正，该版本无论知识库策略如何都停在 `publish_status=pending` 等待 owner 验收。审计动作为 `document.corrected`，记录来源版本、修正片段数与总修正数。响应 `{"version_id", "source_version_id", "job_id", "version_no", "corrected_chunks"}`。

`publish` 请求 `{"decision": "publish" | "reject", "reason": "…"}`。仅 `index_status=indexed` 且 `publish_status=pending` 的版本可决定；`publish` 在同一事务内降级其他版本并把该版本设为当前版本（`published_at` / `published_by_id`），同时把该文档所有版本号更小、仍为 `pending` 的版本标记为 `superseded`（它们已不可能晋升，不再占用复核队列；版本号更大的待验收版本保持 `pending`），随后按工作区设置触发图谱自动构建；worker 在 `auto` 策略下自动晋升时执行同样的清理。若已有更高版本号的当前版本，则该版本标记为 `superseded` 而不是回滚文档；`reject` 保持已索引但永不成为当前版本，文档无当前版本时状态为 `rejected`。决定不可更改（重复请求返回 `409 publish_decision_immutable`），同一 `Idempotency-Key` 幂等返回。已发布版本没有撤回接口：需要回退时上传/重新解析生成新版本再发布。响应 `{"version_id", "document_id", "publish_status", "is_current", "document_status"}`。

`trial-retrieval` 请求 `{"query": "…", "top_k": 5}`。只接受 `indexed` + `publish_status=pending` 的版本（其他返回 `409 version_not_trialable`），演示会话拒绝；调用者需要 `owner` 权限与 AI 消费能力，并经个人预算预检。该版本在本次检索中替代其文档的当前版本，其他文档仍用当前版本，候选（无向量）版本永远不可命中；响应在检索调试字段之外增加 `from_preview_version`，并汇总 `preview_hits`。审计动作 `document.trial_retrieval`。

上传限制由 `MAX_UPLOAD_BYTES` 和 `ALLOWED_UPLOAD_EXTENSIONS` 控制。默认允许 `pdf`、`docx`、`xlsx`、`csv`、`md`、`markdown`、`txt`、`png`、`jpg`、`jpeg`、`webp`。XLSX 每个可见工作表、CSV 整个文件按行切成重复表头的表格片段；隐藏工作表跳过并记警告。单独上传的图片在没有 OCR、视觉或 MinerU 结果时以 `vision_required` 失败且不重试，不再用占位句建立索引。文件名在 API 边界做 Unicode 规范化并保留中文展示名；物理文件使用文档 ID 和版本号组成的不透明路径。重命名只更新展示名和审计记录，不移动版本文件、不重新解析或重建索引；同一知识库名称冲突返回 `409 document_filename_conflict`。

## 异步任务

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/knowledge-bases/{kb_id}/jobs` | `read` | KB 下任务列表；支持 `status`、`document_id`、`latest_per_document`、`limit`、`offset` |
| `GET` | `/jobs/{job_id}` | 任务所属 KB `read` | 单个任务详情 |
| `POST` | `/jobs/{job_id}/retry` | 任务所属 KB `owner` | 原任务 ID 幂等，返回后继任务。仅限自动重试耗尽或入队失败的文档任务。自动重试中、永久失败、原文件缺失或审核状态不允许时返回 409。 |
| `POST` | `/jobs/{job_id}/cancel` | 任务所属 KB `write` / `owner` | 取消 `pending` 任务，或把 `running` 任务标为 `cancel_requested` |

任务类型包括 `ingest`、`reindex`、`reparse`、`extract_graph`。状态包括 `pending`、`running`、`cancel_requested`、`cancelled`、`completed`、`failed`。响应持久化 `progress`、单调递增的 `progress_seq`、`heartbeat_at`、`attempts` 和 `retryable`；前端应按 `progress_seq` 丢弃乱序进度，不能依赖创建任务时的 ORM session。文档类任务返回 `document_version_id`，用于明确任务实际处理的候选版本。

## 检索调试

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `POST` | `/knowledge-bases/{kb_id}/retrieval/debug` | `read` + AI 消费权限 | 返回检索候选；不做答案生成，但可能调用 Embedding/Reranker。供应商不可用（5xx、超时、网关维护页、熔断、请求未发出）时 `503 retrieval_provider_unavailable`；供应商以 401/403 拒绝凭据时 `422 retrieval_provider_credentials_rejected`（配置问题，重试无用）；预算用尽时 `429`，不再是裸 500。`trial-retrieval` 用同一映射 |

请求：

```json
{
  "query": "报销申请期限是多少？",
  "top_k": 8
}
```

响应为候选数组，关键字段包括 `chunk_id`、`score`、`vector_score`、`keyword_score`、`fusion_score`、`rerank_score`、`snippet`、`page_from`、`heading_path`、`block_type`、`asset_id`、`neighbor_of`。

`neighbor_of` 非空表示该片段不是检索命中，而是作为某个命中片段（其 `chunk_id`）的同章节邻段被补充进来：平台设置 `neighbor_expansion_chunks`（0–20，默认 0 即关闭）大于 0 时，重排之后按得分从高到低为命中片段补充 `seq±1` 的相邻片段（每个命中最多前后各一段），条件是同一文档版本、相同 `heading_path`（章节边界即停止；两侧都没有标题路径时，例如 `fast` 或 `auto` 的原生 PDF 路由，退而要求邻段与命中在同一页或页面区间相接）、同一授权知识库集合、且属于实际服务的版本（当前版本，或 owner 试问指定的待验收版本）；邻段紧随其种子之后、沿用种子得分、不参与融合与重排打分，在 `top_k` 截取之后补充（`top_k` 只约束命中数，邻段总数另受该设置约束）。统一会话装包时邻段占用额外的槽位：`max_generation_context_chunks` 只约束命中，邻段不会把弱命中挤出提示词，种子未装入的邻段一并丢弃。评测与试问的命中率、召回、`preview_hits` 只统计命中，不统计邻段（评测明细的候选 trace 带 `neighbor_of`）。统一会话的 `search_kb` 工具调用记录 `neighbor_chunks` 计数。

评测和检索调试除普通 KB 权限外，还要求显式的 AI 消费能力，当前落库字段为 KB permission 的 `can_consume_ai`，对应公共合同 `ai:consume`。缺少该能力返回 HTTP `403 ai_consume_permission_required`；预算不足返回结构化 HTTP `429`，不能绕过预算网关。

## 统一会话

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/assistant/config` | 已登录 | 发布期兼容接口；当前前端不再根据它恢复双入口 |
| `POST` | `/workspaces/{workspace_id}/assistant/turns` | Workspace 成员；回答需范围内 KB `read`，正式写任务另需目标 KB `write` / `owner` | 单入口 SSE；`auto` 使用工作区 generation model 路由到回答、任务或澄清 |
| `POST` | `/workspaces/{workspace_id}/chat` | Workspace 成员，且范围内全部 KB `read` | 统一 SSE 流式问答；新会话可传 `knowledge_base_ids`，省略时解析当前工作区全部可访问、状态为 `active` 的 KB |
| `GET` | `/workspaces/{workspace_id}/conversations` | Workspace 成员 | 仅列出当前用户且当前仍可访问的会话；支持标题参数 `q` 和 `limit`（默认 30） |
| `GET` | `/conversations/{conversation_id}` | 创建者，且范围内全部 KB `read` | 会话详情；返回固化范围和持久化核验状态 |
| `GET` | `/citations/{citation_id}/context` | 能读该会话，且当前仍有引用所在 KB `read` | 读者核对一条引用：引用块与同章节连续前后块、版本与适用状态（U-02）；`window` 0–6，默认 2 |
| `PATCH` | `/conversations/{conversation_id}` | 创建者，且范围内全部 KB `read` | 重命名会话，Body 为 `{"title":"新标题"}` |
| `DELETE` | `/conversations/{conversation_id}` | 创建者，且范围内全部 KB `read` | 删除会话及消息、引用和反馈 |
| `POST` | `/knowledge-bases/{kb_id}/chat` | `read` | 单知识库兼容适配器，保留一个发布周期，新前端不再调用 |
| `GET` | `/knowledge-bases/{kb_id}/conversations` | `read` | 单知识库兼容列表，保留一个发布周期，仅返回范围恰好为该 KB 的会话 |

新会话请求：

```json
{
  "question": "差旅报销多久内提交？",
  "knowledge_base_ids": [
    "00000000-0000-0000-0000-000000000001",
    "00000000-0000-0000-0000-000000000002"
  ]
}
```

新前端使用统一助手请求：

```json
{
  "input": "帮我创建 VPN 故障工单",
  "handling": "auto",
  "knowledge_base_ids": ["00000000-0000-0000-0000-000000000001"],
  "task_knowledge_base_id": "00000000-0000-0000-0000-000000000001"
}
```

`handling` 可为 `auto`、`answer` 或 `task`。`answer|task` 直接覆盖且不调用分类模型；`auto` 使用当前工作区 generation model，以低温度和严格 JSON Schema 输出 `route`、有限 `task_kind`、有限 `ambiguity`、`confidence` 和有限 `reason_code`。Router 只读取当前输入和静态工具目录，不读取检索结果、Memory 或历史，也不调用工具。

`task` 置信阈值为 `0.85`，`answer` 为 `0.70`，其余进入澄清。Provider、超时或 JSON 校验失败时使用保守 fallback：否定写入优先回答，明确写操作进入任务，其他模糊表达进入澄清。首个事件为 `route_decided`；普通 UI 不展示高置信置信标签。后续可能返回 `clarification_required`、`scope_required`、`permission_denied`，确定链路后继续沿用聊天或 Agent Run 事件。澄清发生在 Conversation 创建前；客户端点击选项后携带原始 `input` 和本轮 `handling` 重新提交，只持久化一次。路由只判断链路，不授权写入。

**连续意图（U-01）**：带 `conversation_id` 时，服务端只在调用者能读该会话的前提下，从最近 8 条消息推导受约束的会话状态——最多 3 个经格式校验的工单号，来源限于用户原话与任务消息，知识回答里出现的工单号不计入；状态不发给路由模型。调用模型前先走确定性规则：`算了/不用了/取消…` 返回 `route_decided.route=cancelled` 与 `{"type":"clarification_cancelled","message":"…"}` 并结束（不落库）；指代紧挨动词的跟进（“把它关闭”“关闭这个工单”）在有已知工单时成为对该工单的写任务，否则澄清缺工单号；“那帮我查一下进度 / 它的状态怎么样 / 进度呢”成为对已知工单的查询；“那帮我处理一下”澄清要做什么；提问句式（怎么/如何/吗/？…）从不当成写入。状态只补对象，写入仍需当前输入明确动作并经审批；解析出的工单以“（所指工单：IT-101）”写进任务输入。`route_decided` 新增 `resolved_ticket_key`；请求可带 `resolved_ticket_key`（格式 `ABC-123` 或 `IT-XXXXXXXX`，服务端转大写），用于回答“哪一张工单”的澄清，动作仍从 `input` 判断。

`clarification_required` 新增 `kind`：

```json
{"type":"clarification_required","kind":"missing_target","needs":"ticket_key","message":"要处理哪一张工单？请提供工单号（例如 IT-101）。","options":[{"handling":"answer","label":"只查资料"}]}
{"type":"clarification_required","kind":"missing_action","ticket_key":"IT-101","message":"你想对工单 IT-101 做什么？…","options":[{"handling":"task","label":"查看 IT-101 进度","input":"查看工单 IT-101 的进度"},{"handling":"answer","label":"只查资料"}]}
```

`kind` 另有 `action_or_advice`（原“只查资料 / 执行任务”）与 `unsupported`。选项里的 `input` 是服务端建议的只读改写，客户端应作为新的一轮发送。

继续会话时只允许提交固化的 `conversation_id` 和新问题，不能同时传 `knowledge_base_ids`：

```json
{
  "conversation_id": "00000000-0000-0000-0000-000000000010",
  "input": "那需要哪些附件？",
  "handling": "auto"
}
```

创建时会把实际 KB 集合写入 `conversation_knowledge_bases`。单库会话同时保留 `knowledge_base_id`，多库会话该兼容字段为 `null`。读取、续聊和反馈都会重新校验范围内全部 KB；任一权限被撤销或资料被删除时返回 HTTP 403，错误码 `conversation_scope_access_changed`，不会返回历史回答。

已有会话正在生成时，legacy chat 接口在首个 SSE 事件前返回 HTTP `409 conversation_turn_in_progress`；统一 assistant 已先发 `route_decided` 时，以同错误码的 SSE `error` 结束。PostgreSQL `chat_turn_leases` 记录 holder、过期时间和单调 fencing token，heartbeat 续租；最终写入必须在事务内验证 fencing token。进程内 `asyncio.Lock` 只用于减少同一进程内的数据库竞争，不是多 worker、多副本的一致性边界。

会话详情包含 `workspace_id`、`knowledge_bases`、`updated_at` 和 `messages`。每条 Message 返回 `message_kind=chat|task` 与可空 `agent_run_id`；task turn 持久化一个用户 task Message、一个关联 AgentRun 的 assistant task Message 和一个 AgentRun。RAG 历史只读取 chat Message，任务内容只有可信摘要才能显式进入上下文。

消息的 `verification_status`、`verification_reason` 会持久化；引用除文件、版本、页码、标题路径和片段外，还返回 `knowledge_base_id`、`knowledge_base_name`、可空 `chunk_id` 和 `source_available`。assistant 消息若已开出反馈受理单，附带报告人可见的 `feedback_case {id, status, user_visible_reply, replied_at, updated_at}`（只有状态与回告，没有处理备注、负责人或回归细节），否则为 `null`；见「反馈受理」。来源链接必须使用引用自身的 KB ID；chunk 被重解析替换后，接口继续返回来源快照，但 `source_available=false`，客户端只能打开文档入口。

会话详情里的每条引用另有 `version_status`（`current` 仍是文档当前版本 / `outdated` 文档已换版本或没有当前版本 / `deleted` 来源片段或文档已删除，只剩快照）、`current_version_no` 与 `applicability`（同上，按今天判断）。流式 `done.citations` 不含这三项（回答当时必然是当前版本），但与会话详情一样带 `possible_conflict_document_ids`（同一条回答里引用了疑似同一事项、又没有替代关系的其他文档时列出它们的 `document_id`，否则为空列表）。

`GET /citations/{citation_id}/context`（U-02）先校验会话访问（不存在与他人的引用同为 `404 Citation not found`），再校验当前 KB `read`：

```json
{"citation_id":"…","document_id":"…","document_version_id":"…","filename":"报销制度.md","version_no":1,"heading_path":"报销 > 时限","snapshot":"…","version_status":"current","current_version_no":1,"applicability":{"status":"effective","effective_from":"2026-01-01","effective_until":null,"superseded_by_document_id":null},"context_available":true,"unavailable_reason":"","blocks":[{"chunk_id":"…","seq":4,"block_type":"text","content":"…","cited":false},{"chunk_id":"…","seq":5,"block_type":"table","content":"…","cited":true}],"more_before":false,"more_after":true,"can_open_preview":true,"can_download_original":false}
```

`blocks` 是与引用块同一标题路径、连续相邻的已入库（脱敏）文本，遇到子章节即止。引用的是旧版本且调用者不是 KB owner，或来源已删除时，`context_available=false`，`unavailable_reason` 为 `historical_version` / `source_deleted`，只返回回答时保存的 `snapshot`。`can_download_original` 仅 KB owner 为真（原文件下载权限不变）。

聊天统一经过 `RagExecutionEngine`。`enable_agentic=false` 只关闭高级 corrective/agentic 策略并回退传统检索，不会绕过统一执行、预算、流式或核验合同。

SSE 事件均在 `data:` 中返回 JSON。每个聊天事件包含稳定的 `turn_id`、该 turn 内单调递增的 `sequence` 和 `event_id={turn_id}:{sequence}`；服务端同时输出 SSE `id:` 行。公共事件类型为：

- `started`
- `phase`
- `delta`
- `verification`
- `correction_start`
- `done`
- `error`

直接 chat 请求的第一个事件是 `started`；统一 assistant 则先发带相同 turn identity 的 `route_decided`，进入回答链路后再发 `started`。`started` 确认会话和用户问题已经持久化，客户端应立即绑定本地占位并更新 URL：

```json
{"type":"started","turn_id":"...","sequence":1,"event_id":"...:1","conversation_id":"...","user_message_id":"..."}
```

```json
{"type":"phase","stage":"retrieving","turn_id":"...","sequence":2,"event_id":"...:2"}
{"type":"delta","delta":"差旅报销制度要求","provisional":true,"turn_id":"...","sequence":3,"event_id":"...:3"}
{"type":"verification","supported":false,"status":"partial","reason":"coverage_incomplete","coverage":"partial","confidence":0.42,"turn_id":"...","sequence":4,"event_id":"...:4"}
{"type":"correction_start","reason":"coverage_incomplete","turn_id":"...","sequence":5,"event_id":"...:5"}
{"type":"delta","delta":"纠正后的答案","provisional":false,"turn_id":"...","sequence":6,"event_id":"...:6"}
{"type":"done","message_id":"...","conversation_id":"...","citations":[],"confidence":0.85,"execution":{"policy":"balanced-v1","path":"corrected","model_calls":3,"call_limit":7,"calls_by_purpose":{"embedding":1,"chat":1,"verifier":1},"cost":0.03,"currency":"USD","latency_ms":2400,"corrections":1,"verification_mode":"llm_batch","claims_total":1,"claims_supported":1,"coverage":"complete","degraded_reason":null},"turn_id":"...","sequence":7,"event_id":"...:7"}
```

北京时间当日生成预算不足时返回：

```json
{"type":"error","code":"model_budget_exhausted","message":"今日模型调用预算已用尽，请明日再试或联系管理员调整限额。"}
{"type":"done","message_id":"...","conversation_id":"...","citations":[],"verification_reason":"budget_exhausted"}
```

用户级预算拒绝使用独立事件，客户端应保留历史和草稿并刷新 `/auth/me/budget`：

```json
{"type":"user_budget_exhausted","code":"user_budget_exhausted","message":"..."}
{"type":"user_budget_overdraft_exhausted","code":"user_budget_overdraft_exhausted","message":"..."}
```

可能的阶段包括 `retrieving`、`context_packed`、`drafting`、`verifying`、`regenerating`、`generating`、`no_context` 和 `stream_degraded`。Provider 支持流式时，`delta` 在生成完成前到达且标记 `provisional=true`；不支持流式时必须先发 `stream_degraded`，再显式降级。`verification` 确认草稿；如需替换，`correction_start` 表示客户端必须清空此前 provisional 内容并接收纠正版。数据库只保存 `done` 对应的最终确认答案。`done.execution` 是可选兼容字段，记录本轮调用次数、端到端成本、延迟、纠错和核验摘要；单轮最多 7 次计费 Provider 请求。`verification_reason` 还可能为 `coverage_incomplete`、`verifier_unavailable`、`call_limit_reached` 或 `too_many_claims`。

首次核验为 `no_context` 且首轮检索非空时，若工作区同时开启 `enable_agentic` 与 `enable_regenerate` 且剩余调用额度足够，服务端会做**一次**纠正检索（`tool_calls` 中 `search_kb` 带 `corrective_round: 1, reason: "no_context"`）；只有当纠正检索带来首轮上下文中没有的片段时才重新生成并核验，否则记录 `regenerate` 为 `skipped`（`reason: "no_new_evidence"`）并维持拒答，不再消耗生成调用。首轮检索为空表示没有可访问片段（检索无分数阈值），直接拒答且不调用模型。

`done.verification_status = "partial"` 表示**已交付的部分回答**：正文只保留批量核验判定为 supported 的分句，引用按出现顺序重新编号（`[n]` 对应 `citations[n-1]`），文末以“以下问题未在知识库中找到充分依据：…”或“其余内容未在知识库中找到充分依据，已略去。”说明缺口；`execution.path` 为 `partial`，`supported=false`，`reason` 保留 `coverage_incomplete` 或 `llm_claims_partial:x/y`。一次纠正失败后若纠正稿没有可保留分句，则回退到纠正前草稿的已支持分句。没有任何已支持分句时仍整体拒答（`path=refused`）。`partial` 消息可评分也可报告问题。

首轮复杂问题（以并列方式同时问到条件/步骤/异常/职责/期限/费用等两类以上证据主题，或含多个疑问词）在 `enable_query_rewrite` 与 `enable_agentic` 同时开启、且剩余调用额度足以完成检索、生成和核验时，会在检索前用 1 次 router 调用拆成最多 3 个查询，`execution.path = "complex_planned"`；拆解只影响检索查询，生成与核验仍使用原问题。只问一件事的问题（如“报销流程需要多长时间”）不触发拆解，调用量不变。

`context_packed.context` 描述实际送入模型的上下文：证据按整块装入（不截取片段前缀），`evidence_selection = "whole_chunks_query_first"`；多查询时 `query_coverage[]` 逐查询给出 `status`（`represented` / `unrepresented`）与 `evidence[{citation, query_rank}]`，`citation` 即最终引用编号。`represented` 只说明该查询检索到的片段进入了上下文，不表示该子问题已被回答。完整回答（`supported=true`）的引用按出现顺序重编号，`done.citations` 只包含实际引用的来源且与 `[n]` 顺序一致。所有候选都放不下 `max_prompt_tokens` 时不生成：零模型调用直接拒答，`verification_reason` 与 `execution.degraded_reason` 均为 `context_budget_exhausted`，不进入纠正流程；该原因属于系统/配置故障，反馈只接受 `system_error` 报告。

服务端把整个 assistant/chat producer 与 HTTP 订阅解耦，事件写入带 TTL 的 Redis buffer。新前端为每次逻辑请求生成一个最多 200 字符的 `Idempotency-Key`，首次请求、首事件前的网络重试及携带 `Last-Event-ID` 的恢复请求都复用该值；兼容客户端可以省略，但将失去首事件前重试的 producer 去重保证。服务端按用户、工作区和 Demo sid 隔离幂等映射，避免重跑 Router 或重复启动计费 producer。客户端断线后以相同 POST body、`Idempotency-Key` 和 `Last-Event-ID` 重连，服务端校验 `user_id/workspace_id`（Demo 额外校验 `sid`）后只重放后续序号；客户端按 `turn_id + sequence` 去重。Redis 不可用时当前进程仍可继续流式和本机恢复，但跨副本恢复返回 HTTP `409 stream_resume_unavailable`，客户端必须查询最终 Conversation/turn 状态。该机制不能承诺 producer 进程与 Redis 同时失效时无损恢复，且尚未完成 staging 多副本故障注入。

仅断开 SSE 订阅不会取消 Provider producer。用户点击停止时，客户端先调用 `POST /assistant/turns/{turn_id}/cancel`（legacy chat 为 `POST /chat/turns/{turn_id}/cancel`），收到 `cancel_requested` 后再 abort 订阅；跨 worker 取消通过 Redis 信号传递。服务端会保留已保存的用户问题，并写入零 token、零成本、无引用的 assistant 终态 `本轮生成已停止。`，其 `verification_reason` 为 `generation_cancelled`。未收到 `started` 前的失败不会创建可见 chat 消息；取消占位不可提交任何反馈；预算拒绝、生成失败等占位不可评分（HTTP `422 feedback_requires_answer_message`），但可以用 `kind=issue_report` 报告未解决问题，见「反馈」。

### 引用、执行记录与费用

问答结束事件和历史消息使用同一组 `citation_index`，从 1 开始。历史记录的 `order_verified=false` 表示编号无法验证。生成期间来源丢失时保留原编号、标记 `source_available=false`，答案降为 `partial`，原因是 `citation_source_changed`。

仅非 Demo 平台管理员可看平台诊断。普通用户的问答及 Agent 事件、任务结果和受理单执行记录会移除调用明细、耗时和切换信息。兼容接口中保留的数字零值不能用来推算实际费用。

- `GET /admin/observability/summary` 的 `issue_rate` 以完成、降级、失败的请求为分母，分母为零时返回 null。取消、拒绝、待审批和处理中分别计数。`missing_trace_count` 统计缺少记录的问答，`missing_failover_count` 还包含未采集切换数据的历史记录。
- `GET /admin/observability/traces?status=issues` 同时筛选失败与降级。明细入口是 `GET /admin/observability/traces/{kind}/{item_id}`。总费用为问答费用加 Agent 已结算或保守扣费金额。预留金额单列，缺少账本的任务费用为 null。

## IT 服务台 Agent

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `POST` | `/knowledge-bases/{kb_id}/agent-runs` | `read`；含写工具时 `write` / `owner` | 创建受控任务并以 SSE 返回计划和审批状态 |
| `GET` | `/agent-runs` | 已登录 | 当前用户可访问任务摘要；支持 `workspace_id`、`knowledge_base_id`、`q`、`status`、`limit`，按 `updated_at` 倒序。`pending_approval_for=true` 时，受指派复核者可看待处理项；Demo 模拟项只对受指派平台管理员返回脱敏摘要 |
| `GET` | `/agent-runs/{run_id}` | 创建者或 admin，且具备 KB `read` | 读取任务、工具步骤和审批记录；Demo 正文仍只允许匹配 `user_id + sid` 的访客读取 |
| `POST` | `/agent-runs/{run_id}/cancel` | 创建者或 admin，且具备 KB `read` | 停止 `planning/running` 任务并持久化为 `cancelled` |
| `POST` | `/agent-runs/{run_id}/approvals/{approval_id}` | 创建者、指派复核者或平台 admin | 明确批准或拒绝一次写操作；Demo 模拟项仅允许受指派平台管理员以精确 `approval_id` 处理 |

创建请求：

```json
{"question":"帮我创建 VPN 无法连接的工单"}
```

SSE 依次可能返回 `run_started`、`plan`、`delta`、`correction_start`、`step_completed`、`approval_required`、`error`、`done`。知识检索步骤复用 RAG 生成、引用验证和有限重生成；文本事件携带 `run_id` 和 `step_id`，`delta.provisional=true` 表示尚未完成验证，`correction_start` 要清除该步骤的旧草稿。提交后的 `step.result` 包含 `answer`、`delivery_outcome`、`verification_status`、`verification_reason`、`coverage` 和实际对齐的 `citations`；单步知识检索成功完成时，`run.result` 同时暴露这些字段。`delivery_outcome=answer|refusal` 表示实际交付结论，澄清为 `null`；验证不可用、调用上限和预算失败不作为拒答成功。多步骤计划不合并为单一结论。知识回答的总超时由 `AGENT_KNOWLEDGE_TIMEOUT_SECONDS` 控制，默认180秒；工单工具沿用10秒的 `AGENT_TOOL_TIMEOUT_SECONDS`。

计划只允许 `search_knowledge`、`get_ticket`、`create_ticket`、`update_ticket`；创建和更新工单必须先得到 `approval_required` 对应审批的确认。审批重复提交已批准的请求只返回既有 Run，不重复执行写操作。

Run 状态包含 `pending`、`planning`、`running`、`awaiting_approval`、`completed`、`denied`、`failed`、`cancelled`。Run 响应包含 `execution_mode=normal|simulated` 和 `simulated`。重复取消 `cancelled` Run 幂等返回；等待审批时返回 HTTP `409 approval_decision_required`，其他终态返回 HTTP `409 agent_run_not_cancellable`。

Demo task 始终使用 `execution_mode=simulated`。创建/更新仍要求审批，系统会稳定选择一个 active、非 Demo 平台管理员作为复核者；没有可用管理员时返回 `demo_approval_reviewer_unavailable`，不会创建无归属 pending 审批。`pending_approval_for=true` 的 Demo 摘要包含 `pending_approval_id`、工具和过期时间，但原始问题、Conversation、sid、trace 和工具参数均不返回。管理员不能通过普通 Run 详情读取 Demo 正文。批准后只写 AgentRun/Step 并返回 `SIM-{Run ID 前 8 位}`；不会调用 Jira，也不会创建 `ServiceTicket` 或 `ExternalWriteOperation`。Demo 读取 Run 仍必须匹配相同 `user_id + sid`。

审批请求：

```json
{"decision":"approved"}
```

## 工作区、记忆与成本

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/workspaces` | 登录用户 | 列出可访问工作区；平台 admin 返回全部 |
| `POST` | `/workspaces` | 非 Demo 登录用户 | 创建工作区 |
| `PATCH` | `/workspaces/{id}` | Workspace `owner` / `admin` 或平台 admin | 重命名工作区 |
| `GET` | `/workspaces/{id}/members` | 非 Demo Workspace 成员或平台 admin | 返回成员 `user_id`、`email`、`display_name`、`role` |
| `PUT` | `/workspaces/{id}/members` | Workspace `owner` / `admin` 或平台 admin | 新增或修改成员角色；唯一 owner 不可在此降级，所有权转移需要独立流程 |
| `DELETE` | `/workspaces/{id}/members/{user_id}` | Workspace `owner` / `admin`、平台 admin 或成员本人退出 | 移除成员并清理该工作区 KB 权限；owner 和唯一 KB owner 受保护 |
| `POST` | `/workspaces/{id}/transfer-ownership` | 当前 owner 或平台 admin | 将团队工作区所有权转移给已有成员 |
| `GET/PUT` | `/workspaces/{id}/ai-policy` | 平台 admin | 查看或配置预算、主/降级模型和上下文上限 |
| `POST` | `/workspaces/{id}/ai-policy/overrides` | 平台 admin | 创建当日临时预算恢复，必须提供原因 |
| `GET` | `/workspaces/{id}/costs` | 平台 admin | 按日期、用途、模型、用户与 Agent Run 聚合成本；支持 `date_from`、`date_to`、`user_id`、`model`、`purpose`、`agent_run_id` 过滤 |
| `GET` | `/workspaces/{id}/experience-metrics` | Workspace `owner` / `admin` 或平台管理员 | 体验指标，每个比率带分子/分母；可选 `date_from`、`date_to`（`YYYY-MM-DD`，按回答消息的创建时间取闭区间日，`date_to < date_from` 返回 422 `invalid_window`）；字段口径见「反馈受理」末尾的「体验指标口径」 |
| `GET` | `/memories` | 登录用户 | 只查询 active 的个人全局记忆；可传 `workspace_id` 查看 active 项目共享记忆 |
| `POST` | `/memories/{id}/reject` | 私有记忆所有者；共享记忆 `owner` / `admin` | 清除原文并保留不可逆 suppression 指纹，阻止同值自动重建 |
| `DELETE` | `/memories/{id}` | 个人所有者或工作区管理员 | 物理删除单条记忆 |
| `DELETE` | `/memories?scope=global_private` | 登录用户 | 物理删除当前用户全部状态的个人全局记忆；重复调用保持 204 |

Demo 用户可以列出工作区和查看种子工作区概况，但不能创建、重命名或维护成员，也不能读取 AI policy、体验指标与成本治理数据。Demo 的 `GET /memories` 固定返回空列表，拒绝、删除和清空 Memory 返回 HTTP `403 demo_capability_denied`。

## 反馈

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `POST` | `/feedback` | 消息所属会话创建者，且范围内全部 KB `read` | 对 `message_kind=chat` assistant 消息提交或更新反馈；同一用户对同一消息只保留最后一次提交 |

反馈分两种 `kind`，二者不共用统计分母：

- `answer_rating`（默认）：评价已交付的回答，必须带 `rating`（`useful` / `not_useful`），`comment` 可选。只允许用于最终核验为 supported（或未核验的历史回答）的消息；对拒答、覆盖不全、生成失败等消息提交会返回 HTTP `422 feedback_requires_answer_message`。
- `issue_report`：报告未解决的一轮，必须带 `reason`（`wrong_refusal` 应有资料却被拒答、`missing_knowledge` 资料确实缺失、`partial_answer` 只回答了一部分、`system_error` 系统故障），不接受 `rating`。只允许用于 `verification_status` 为 `unsupported` 或 `partial`、`verification_reason` 属于拒答或故障原因，或内容为失败占位的消息；对完整回答或取消占位提交会返回 HTTP `422 feedback_message_not_reportable`。`verification_status=partial` 的已交付部分回答同时接受 `answer_rating` 与 `issue_report`。

请求：

```json
{
  "message_id": "00000000-0000-0000-0000-000000000000",
  "rating": "useful",
  "comment": "引用不匹配"
}
```

```json
{
  "message_id": "00000000-0000-0000-0000-000000000000",
  "kind": "issue_report",
  "reason": "wrong_refusal",
  "comment": "知识库里有《VPN 接入手册》第 3 节"
}
```

`rating` 可选 `useful`、`not_useful`。

响应在原字段外附带 `case`：`issue_report`，以及带 `comment` 的 `not_useful` 评价，会为该轮开出一条反馈受理单并返回报告人视图 `{id, status, user_visible_reply, replied_at, updated_at}`；无评论的 `not_useful` 与 `useful` 只进指标，`case=null`。同一消息再次提交会同步受理单：改为不需受理的评价时，仍为 `open` 的受理单被驳回（备注追加 `reporter_withdrew`），已开始处理的受理单交由受理人决定，两种情况响应里都仍返回该受理单；对已解决的受理单、或报告人自己撤回后驳回的受理单再次报告会把它重新打开（回归结果与旧回告清空），受理人驳回的受理单不会被报告人重开（新评论仍记录在单上）。演示会话不开受理单。

## 反馈受理

O-02：一条报告从提交到修复、回归、回告的最小闭环。受理单只保存被报告的那一轮的脱敏快照（用户问题、系统回答、核验状态/原因、引用定位：文档/版本/页码/标题路径/chunk，不含引用正文），受理人从快照工作，不能读取报告人的会话；快照与会话、反馈行、知识库解耦（外键均 `SET NULL`，只随工作区级联删除），会话被删除后受理记录仍在。用户反馈不会自动改写任何答案或知识内容。

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/workspaces/{id}/feedback-cases` | 受理人：Workspace `owner` / `admin` 或平台管理员；相关知识库的 `owner` 只读可见（只列出其知识库范围内的单） | 队列；查询参数 `status`、`category`、`assignee_id`、`limit`（默认 50，最大 200）、`offset`；其他成员 403 `feedback_case_access_denied` |
| `GET` | `/feedback-cases/{id}` | 同上 | 受理单详情；`viewer_role` 为 `handler` 或 `kb_owner`；非本工作区成员得 404 |
| `PATCH` | `/feedback-cases/{id}` | 受理人 | 分类与指派：`category`、`assignee_id`（须为本工作区 owner/admin 或平台管理员，否则 422 `assignee_not_eligible`）、`linked_document_version_id`（须属于本工作区，否则 422 `linked_version_not_in_workspace`；更换会清空回归结果）、`handler_note`、`user_visible_reply`（写入即记录 `replied_at`）；传 `null` 可清空负责人/关联版本。已解决/已驳回的受理单只能改备注与回告，改类别/负责人/关联版本得 409 `case_closed` |
| `POST` | `/feedback-cases/{id}/transition` | 受理人 | 状态流转，必须带 `Idempotency-Key`；Body `{status, reason?, user_visible_reply?}`；违规流转 409 |
| `POST` | `/feedback-cases/{id}/regression` | 受理人，且对回归范围内每个知识库有 `read` + AI 消费权限（`require_kb_ai_consume`，平台管理员豁免）；走个人预算预检、工作区预算熔断与成本归属 | 用原问题对当前服务内容重跑；Body `{mode: "answer" \| "retrieval"}`，默认 `answer`。工作区角色不是成本授权：没有知识库权限的受理人得 403 `knowledge_base_access_denied` / `ai_consume_permission_required` |
| `POST` | `/feedback-cases/{id}/eval-question` | 受理人，且目标知识库 `write` / `owner` | 把原问题加入该知识库的实时评测问题（`suite_name=feedback-cases`、`case_id=feedback-case:<id>`、`expected_doc_id` 指向关联修复版本的文档），不进入冻结基线；多知识库范围时必须传 `knowledge_base_id`（422 `knowledge_base_required` / `knowledge_base_not_in_scope`），重复调用返回同一问题 |

状态与流转（`TRANSITIONS`，其余组合 409 `invalid_transition`）：

- `open → triaged | in_progress | dismissed`；`triaged → in_progress | dismissed`；`in_progress → fixed | dismissed`；`fixed → resolved | in_progress | dismissed`；`regression_failed → in_progress | dismissed`；`resolved`、`dismissed` 为终态（只有报告人再次报告才会重开，且受理人的驳回不会被重开）。任何未关闭状态都可以带理由驳回，这样知识库被归档、原问题无法独立重问等无法修复的单不会永远停在“处理中”。
- `fixed → resolved` 要求 `regression_status = passed`，否则 409 `regression_required`；`dismissed` 必须带 `reason`（409 `dismiss_reason_required`）。
- 进入 `in_progress` 或 `fixed` 都会把回归结果清回 `not_run`：回归必须在受理人声明“已修复”的状态上重新跑。
- 幂等：同一受理单收到相同 `Idempotency-Key` 且目标状态相同时原样返回当前状态，不再次流转也不再记审计；相同键换了目标状态得 409 `idempotency_key_reused`（存储的是键的摘要绑定目标状态，键最长 200 字符）。每次实际流转写 `audit_logs`（`feedback_case.transition`，含 from/to/reason/idempotency_key）。
- `category` 取值：`missing_knowledge`、`wrong_answer`、`retrieval_miss`、`wrong_refusal`、`system_failure`、`other`，空串为未分类；报告原因 `wrong_refusal`/`missing_knowledge`/`system_error` 会预填对应类别。

回归（`regression_status`：`not_run | pending | passed | failed`，详情在 `regression_detail`，只含定位与核验字段，不含答案正文）：

- `answer`：通过与聊天相同的执行引擎（检索 → 生成 → 核验 → 纠正）重答原问题（不带会话历史，指代上文的追问无法独立重问），不创建会话或消息；`passed` 当且仅当核验为 `supported` 且引用命中 `linked_document_version_id`（未关联版本时至少有一条引用），否则 `failed`。核验原因属于系统/预算故障（`generation_failed`、`call_limit_reached`、`verifier_unavailable`、`budget_exhausted` 等）时记 `not_run` 并写 `regression_detail.infrastructure_failure`：故障证明不了内容对错，也不会把 `fixed` 的单推入 `regression_failed`。
- 并发保护：结果按回归开始时的状态与关联版本计算，写入前对受理单行加锁重读；期间状态或关联版本被别人改过则记 `not_run` 并标 `regression_detail.stale=true`，不会让一个从未针对新版本跑过的“通过”解锁 `resolved`。
- `retrieval`：只检索，不生成；命中修复版本记 `pending`（说明修复可被检索到，但不能解锁 `resolved`），未命中记 `failed`。邻段扩展带入的片段不算命中。
- 状态副作用：`fixed` 上回归 `failed` 自动进入 `regression_failed`；`regression_failed` 上回归 `passed` 回到 `fixed`；其余状态只记录结果。已解决/已驳回的受理单 409 `regression_not_allowed`；报告时的知识库已归档或删除时 409 `regression_scope_unavailable`。
- 范围：报告时会话的知识库集合中仍为 `active` 的部分；费用记在工作区与受理人名下（`request_id` 前缀 `feedback-regression:`）。

所有自由文本（报告人评论、处理备注、回告、问题与回答快照）在落库前经 `redact_text_value` 脱敏；受理人看到的引用只有定位，需要原文时按现有文档预览权限自行打开。

受理单关联版本必须属于原问题范围内仍可访问的活动知识库。多库问题转为评测题时显式指定目标库，已绑定修复文档时目标必须与文档同库。重复提交到不同库返回 `409 eval_target_mismatch`。受理人可从列表或详情的 `linked_document_knowledge_base_id` 和 `linked_eval_knowledge_base_id` 获取实际归属。

回归执行期间输入或资料变更后，旧请求返回 `409 regression_superseded`，不会覆盖新结果。关单时历史证据不完整、范围变化或版本失效会清除旧通过结果并返回 `409 regression_evidence_changed`。响应 `detail.stale_reason` 和受理单的 `regression_detail.stale_reason` 说明原因：证据不足、问题或范围变化、引用版本已停用、制度尚未生效、过期或已被替代。核对当前依据后重新回归。

### 体验指标口径（O-03）

`GET /workspaces/{id}/experience-metrics` 的结构化字段（批次 D 保留一个批次的旧平铺字段 `reliable_answer_rate`、`no_context_rate`、`helpful_rate`、`rating_count`、`issue_report_count`、`agent_completion_rate` 已在收尾批次删除，客户端改读下列字段）：

- `window {date_from, date_to}`：回显查询窗口；所有人群都按**回答消息**的创建时间落入同一窗口，评价、报告、受理单跟随它们评价的那条回答。
- `verified_answer_rate {numerator, denominator, rate}`：核验为 `supported` 的回答 / 全部 assistant chat 回答。核验通过只说明引用核验通过，不代表业务上回答正确。`rate` 在分母为 0 时为 `null`，不是 0。
- `no_context {…}`：`verification_reason = no_context` 的回答 / 全部回答。
- `helpful {…}`：`useful` 评价 / 全部 `answer_rating`（报告不进分母）。
- `feedback_coverage {answers, ratings, reports, covered, rate}`：至少收到一条评价或报告的回答占比。
- `resolution {answers, resolved, reported_unresolved, dismissed, rated_useful, rated_not_useful, unknown}`：每条回答恰好落入一个桶——有受理单按受理单状态（`resolved` / 非终态计 `reported_unresolved` / `dismissed`），否则按最后一条评价（`useful` / 无评论的 `not_useful`），什么反馈都没有的回答计 `unknown`；无反馈永远不会被算成成功。
- `agent_execution_success {…}`：状态为 `completed` 的任务运行 / 全部运行，衡量“执行成功”而非业务解决。
- `business_outcome {runs, completed_runs, confirmed_resolved, open, unknown}`：工作区知识库下的工单，适配器报告 `resolved`/`closed`/`done` 才计 `confirmed_resolved`，其余状态计 `open`；已完成但没有工单记录的运行计 `unknown`。
- 样例口径：拒答（`unsupported/no_context`）→ `verified` 分母内、`no_context` 分子内，若被报告则 `reported_unresolved`；部分回答（`partial`）→ `verified` 分母内但不在分子；系统失败占位（`generation_failed` 等）→ 同拒答，通常被报告为 `system_error`；无反馈的完整回答 → `verified` 分子内、`resolution.unknown`；工单已创建但仍 `open` → `business_outcome.open`，不算解决。

## 评测

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/knowledge-bases/{kb_id}/eval/questions` | `read` | 评测问题列表 |
| `POST` | `/knowledge-bases/{kb_id}/eval/questions` | `write` / `owner` | 创建评测问题 |
| `DELETE` | `/eval/questions/{question_id}` | 问题所属 KB `write` / `owner` | 删除评测问题 |
| `POST` | `/knowledge-bases/{kb_id}/eval/run` | `read` | 运行评测 |
| `GET` | `/knowledge-bases/{kb_id}/eval/runs` | `read` | 评测历史 |

运行评测请求：

```json
{
  "top_k": 8,
  "run_generation": false,
  "business_date": "2026-09-01"
}
```

`business_date`（可选，收尾批次）：按这一天判断文档适用期（I-07），不传即今天（北京时间）；实际使用的日期记在 `config.business_date`，是否显式固定记在 `config.business_date_pinned`；显式固定的运行只与固定在同一天的运行比较基线，未固定的运行只与未固定的运行比较。与另一次运行比较时用同一判断日重跑，文档到期就不会让结果漂移。它只固定适用期判断，版本与替代关系按当前状态读取。

返回指标包括 `hit_at_k`（至少命中一个期望 chunk 的问题占比）、`recall_at_k`（命中的期望 chunk 数 / 全部期望 chunk 数）、`mrr`、`ndcg_at_k`、`citation_accuracy`、`faithfulness`、`avg_latency_ms` 和 `total_cost`。不得把单命中率标成 Recall@K。
生成评测遇到预算不足时返回 HTTP `429`；`run_generation=false` 的纯检索评测不受生成预算影响。

## Settings

Settings 接口仅 `admin` 可用。返回值会脱敏密钥，只返回 `*_api_key_set`。

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET` | `/admin/settings` | 获取有效平台配置 |
| `PUT` | `/admin/settings` | 部分更新平台配置 |
| `GET/PUT` | `/settings` | 已弃用的 admin-only 兼容别名；保留一个发布周期 |

`PUT /admin/settings` 支持部分更新。可更新字段见 [configuration.md](configuration.md) 的“运行时 settings”。连接 ID 必须存在、状态为 `ready` 且包含目标 capability；失败统一返回结构化 HTTP `422`：`provider_connection_not_found`、`provider_connection_not_ready` 或 `provider_capability_mismatch`。

响应额外包含当日 `budget_date`、`daily_model_cost_spent`、`daily_model_cost_reserved`、`daily_model_cost_remaining`。预算启用但 catalog 模型未知或 custom 单价无效时，更新返回 HTTP `422`。

## Provider 连接池

Provider 连接池接口全部仅平台 `admin` 可用。所有响应只返回 `api_key_configured`、`api_key_hint`、`credential_source` 和检测状态，永不返回密文或明文密钥。

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET/POST` | `/provider-connections` | 列表或创建连接；创建时 `api_key` 为 write-only |
| `PUT` | `/provider-connections/{id}` | 修改名称、Base URL 和能力 |
| `POST` | `/provider-connections/{id}/credentials` | 设置或替换 API Key |
| `DELETE` | `/provider-connections/{id}/credentials` | 删除已保存密钥并将连接标为待检测 |
| `POST` | `/provider-connections/{id}/test` | metadata 刷新模型目录，或用可选请求体真实验证指定模型 |
| `DELETE` | `/provider-connections/{id}` | 删除未被全局设置或工作区引用的连接 |

创建连接、替换 API Key 或修改 Base URL 后会自动执行一次 metadata 发现。`/models` 不存在、超时、鉴权失败或响应格式错误时不会清空既有目录和已验证模型。演示连接与只读部署环境连接明确返回 `model_discovery_status=unsupported`，仅展示配置模型。

工作区 AI 策略增加 `primary_connection_id`、`fallback_connection_id` 和 `max_output_tokens`。连接 ID 必须与对应的非空模型名成对配置，否则更新接口返回 `422 workspace_connection_model_required`。最大输出范围为 `256–16384`；内容生成使用该值，查询改写、验证、图谱抽取、Vision/OCR 继续使用较小的用途级上限。

## Provider 价格

模型价格接口全部仅平台 `admin` 可用。同步或手工录入只创建候选报价；进入预算计算前仍需明确批准并记录汇率快照。

| 方法 | 路由 | 说明 |
|---|---|---|
| `GET` | `/model-prices` | 查询报价；支持 `connection_id`、`model`、`capability` 和 `status` |
| `POST` | `/model-prices/sync` | 从 Models.dev 同步候选报价 |
| `POST` | `/model-prices/manual` | 创建手工候选报价 |
| `POST` | `/model-prices/{quote_id}/approve` | 批准报价并固化 USD 换算 |
| `POST` | `/model-prices/{quote_id}/reject` | 拒绝候选报价 |

批准动作会写审计日志。未知模型、缺少可用价格或自定义价格配置无效时，预算相关设置拒绝启用，不能静默按零成本运行。

按 token 计价的报价可以另带 `source_cache_read_price`（缓存命中）和 `source_cache_write_price`（缓存写入），单位同为每百万 token，批准时按同一汇率换算为 `cache_read_price_usd`、`cache_write_price_usd`。缓存 token 算在输入 token 之内；报价不带缓存价时按输入价计。Models.dev 同步会带上目录里的 `cache_read`、`cache_write`。

流式调用会向供应商请求最终用量（`stream_options.include_usage`），账本按上报的输入、输出（含思考 token）和缓存 token 结算，写入 `model_cost_entries.token_cache_read`、`token_cache_write`。供应商不支持该选项或没有返回用量时，按本地估算结算，并在 `charge_reason` 记 `stream_usage_estimated`。

## GraphRAG

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/knowledge-bases/{kb_id}/graph` | `read` | 返回实体和关系数量 |
| `POST` | `/knowledge-bases/{kb_id}/graph/build` | `write` / `owner` | 入队构建图谱任务 |

如果已有未完成的 `extract_graph` 任务，构建接口会返回 `already_queued`，不会重复入队。

聊天侧 GraphRAG 只从 PostgreSQL 查询 bounded top-K 邻域，不把整张图拉回 Python。查询前检查 KB 范围内实体/关系总量；超过 `GRAPH_MAX_ENTITIES_PER_KB` 或 `GRAPH_MAX_RELATIONS_PER_KB` 时自动降级到非图检索，每跳关系数受 `GRAPH_QUERY_RELATION_LIMIT` 限制。

## 审计日志

| 方法 | 路由 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/audit-logs` | admin | 最近 200 条审计日志 |

当前审计覆盖登录、文档操作、权限授予/撤销、settings、用户管理、Provider、记忆和工作区治理等关键操作。密码与记忆原文不会写入相关审计元数据。

## 线上质量抽检（Q-12）

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/admin/quality-samples` | 平台管理员 | 按时间倒序列出抽检样本，可按 `sample_date`、`low_score` 过滤，`limit` 取 1–200 |

每条样本包含以下字段：

- `status`：`scored`、`judge_failed` 或 `context_missing`；
- `scores`：`faithfulness`、`citation_accuracy`、`answer_relevancy`；
- `low_score` 与 `low_score_reasons`：原因取值为 `faithfulness_low`、`citation_support_low`、`off_topic`；
- `judge_model`；
- 脱敏后的问题与回答快照；
- `citations`：每条只有 `chunk_id` 与 `content_sha256`；
- `feedback_case_id`：低分时自动开的受理单，其 `source_kind` 为 `quality_sample`，`feedback_id` 与 `reporter_id` 为空，`reporter_reason` 为 `low_quality_score`。

样本跨工作区，所以只有平台管理员能读。受理单仍按原有规则，由所属工作区的处理人查看和处理。



## 数据与评测中台（2026-11-04）

概览 `candidate_pending` 按所有待发布版本计数，治理待办按文档去重。`GET /data/assets?facet=publication` 返回含待发布版本的文档，`pending_versions` 列出版本号，现行版本与最新版本另列。任务的 `failure_kind` 标明失败类别，`manual_retry_allowed` 表示可申请重试，后继任务的 `retry_of_id` 指向原任务。

`/data/assets`、`/data/governance`、`/data/jobs` 按工作区和既有 KB 授权聚合。`POST /data/snapshots` 固定知识版本，owner/admin 可通过 `GET /data/snapshots?knowledge_base_id=` 查看历史快照。

`/eval/datasets` 管理草稿，`POST /eval/datasets/{id}/publish` 发布不可变题集；`GET /eval/datasets/{id}/versions/{version_id}/export` 导出该版本。`POST /eval/tasks` 必须带 `Idempotency-Key`、`dataset_version_id` 和正数 `max_cost_usd`，返回 `202` 与任务 ID。任务支持进度/结果查询、`cancel`、JSON/Markdown `report` 与终态 `review`；`/eval/policies` 管理默认关闭的规则，`GET /eval/events` 返回脱敏派发结果。

`POST /eval/ci-reports` 由 owner/admin 导入现有 CI JSON，记录为单独的外部历史证据，不能作为本系统的正式基线或模型费用。

旧同步评测 API 保持兼容。后台任务要求独立 `evaluation` worker，权限、状态及运行示例见 [操作说明](data-evaluation-platform.md)。
