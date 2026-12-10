# Security Notes

本文记录当前安全边界、已实现保护和生产化缺口。项目当前定位是受控环境 Beta 和工程展示，不能直接按企业级公网生产系统暴露。

## 认证

- 登录接口使用 OAuth2 password form。
- 浏览器使用 `Secure + HttpOnly + SameSite=Lax` 认证 Cookie；前端发送 `credentials: include`，不把 bearer token 存入 `localStorage`。
- 凭据优先级：请求携带非空 `Authorization: Bearer` 时**只验 Bearer**；否则使用 access cookie。Bearer 无效不会回退到 cookie 身份，避免跨身份混用。
- 非安全请求使用 double-submit CSRF：前端读取非 HttpOnly 的 CSRF Cookie，并原样发送 `X-CSRF-Token`。`DEBUG=false` 时还要求 `Origin` 或 `Referer` 的 origin 属于 `CORS_ORIGINS`（可用 `CSRF_REQUIRE_ORIGIN` 覆盖）。CLI 和服务客户端可继续使用响应体中的 JWT 与 `Authorization: Bearer`（无 auth cookie 时不走 CSRF）。
- JWT 强制校验 `exp`、`iat`、`iss`、`aud`、`ver` 和 `jti`。`DEBUG=false` 时 `JWT_SECRET` 至少 32 字节。密码重置递增用户的 `token_version`，使旧 token 立即失效。
- 登录失败按账号和 IP 分别限流，并在阈值后临时锁定；返回 `429` 和 `Retry-After`。Redis 不可用时降级为进程内限流（多副本下偏弱，属 degrade 而非 fail-open 无限制）。
- 停用用户无法继续通过 token 鉴权。
- 默认 token 有效期为 `ACCESS_TOKEN_EXPIRE_MINUTES=1440`。
- `is_demo=true` 的普通用户每次登录都会获得随机 JWT `sid`，有效期默认 120 分钟；Demo 临时数据访问必须同时匹配 `user_id + sid`。
- 新建用户、管理员重置密码和新的非调试 seed 统一执行 12–128 字符限制，允许 Unicode 与密码短语。新哈希使用 `bcrypt_sha256` 避免 bcrypt 的 72 字节截断，既有 bcrypt 哈希仍可验证，数据库用户不被强制改密。
- API 响应增加 CSP、`X-Content-Type-Options: nosniff` 和 Referrer Policy；`DEBUG=false` 时增加 HSTS。反向代理仍必须正确终止 HTTPS。

生产前必须修改：

- `JWT_SECRET`
- `ADMIN_EMAIL`
- `ADMIN_PASSWORD`
- 数据库密码
- CORS 来源

启用访客 Demo 时还必须设置独立的 `DEMO_EMAIL`、高强度 `DEMO_PASSWORD`、会话时长和单用户日预算。Demo 凭据不得复用平台管理员账号，也不得显示在登录页面。

`DEBUG=false` 且 `JWT_SECRET=change-me-in-prod` 时，后端配置校验会拒绝启动。

## 角色

| 角色 | 能力 |
|---|---|
| `admin` | 用户管理、Provider、高级系统设置、审计日志、全部 Workspace 和 KB 访问 |
| `user` | 只能访问所属 Workspace 和被授权的 KB；Workspace owner 可维护成员和名称，但不能读取或修改平台 AI policy、Provider、成本或用户管理 |

用户管理接口均要求 admin。系统会阻止停用或降权最后一个启用中的 admin。

Demo 不是 RBAC role，而是普通 `user` 上的 `is_demo` 标记。它只能使用助手、引用、反馈、会话偏好和模拟 Agent；禁止工作区/KB 修改、上传、成员权限、评测、Memory、平台设置和真实外部写入。

## KB 权限矩阵

| 操作 | read | write | owner | admin |
|---|---:|---:|---:|---:|
| 查看 KB | 是 | 是 | 是 | 是 |
| 检索调试 | 需 `ai:consume` | 需 `ai:consume` | 需 `ai:consume` | 是 |
| 聊天问答 | 是 | 是 | 是 | 是 |
| 查看文档/版本/资产/解析预览 | 是 | 是 | 是 | 是 |
| 上传文档 | 否 | 是 | 是 | 是 |
| 重命名文档 | 否 | 是 | 是 | 是 |
| reindex / reparse | 否 | 是 | 是 | 是 |
| 删除文档 | 否 | 是 | 是 | 是 |
| 创建评测问题 | 否 | 是 | 是 | 是 |
| 删除评测问题 | 否 | 是 | 是 | 是 |
| 图谱构建 | 否 | 是 | 是 | 是 |
| 修改 KB | 否 | 是 | 是 | 是 |
| 删除 KB | 否 | 否 | 是 | 是 |
| 授权/撤销权限 | 否 | 否 | 是 | 是 |

admin 绕过 KB 权限限制。普通用户的权限过滤下推到检索层，避免越权 chunk 进入 LLM 上下文。

**解析预览的版本门（finding-15 纵深防御，含 admin 决策）：** `parse-preview` 对非 current 且非 `candidate` 的历史/被拒/failed 版本要求 `owner` 级权限——这些版本可能残留未脱敏中间态。`is_current` 或 `index_status=candidate` 的版本对所有可读角色开放，其候选 chunks 在持久化时已统一脱敏（extraction 阶段先脱敏再落库，候选阶段发生在 embedding Provider 之前，见 `test_candidate_review_path_persists_only_redacted_chunks`）。admin 也能预览 owner-only 的历史版本：这是有意的 admin 兜底能力（与审批 backstop、审计查询一致），admin 访问会照常写入审计日志；如需收紧为"admin 仅在审批/治理上下文中预览"，须另行产品决策并同步本矩阵。

评测和检索调试要求普通资源权限外的显式 AI 消费能力，当前由 KB permission 的 `can_consume_ai` 落库，对外合同记为 `ai:consume`。缺少能力返回 `403 ai_consume_permission_required`，预算不足返回结构化 `429`。

**迁移 0031 兼容策略：** 升级时会把既有 `write`/`owner` 行回填为 `can_consume_ai=true`，以保留历史上可跑 eval/debug 的用户；**新授权默认 false**，必须显式勾选。运维若需要最小权限，可在管理面批量收回，不要回滚 0031。

统一会话只允许使用同一 Workspace 内、状态可用且当前用户有 `read` 权限的 KB。创建时把实际集合固化到 `conversation_knowledge_bases`；读取、续聊和反馈都会重新校验完整集合。任一权限被撤销时返回 `conversation_scope_access_changed`，不会把旧回答或无权片段返回给调用方。

最外层助手 Router 只读取当前用户输入和有限工具目录，使用当前工作区 generation model 的低温度、严格 JSON Schema 分类返回 `answer`、`task` 或 `clarify`；不读取知识片段、历史消息或 Memory，也不调用工具。Provider 超时、失败或输出校验失败时才进入保守的确定性 fallback：否定写入优先回答、明确写操作进入任务、其他模糊表达进入澄清。用户显式选择 `answer` / `task` 会跳过分类模型。

路由结果不是授权。只读工具仍需 KB `read`，正式写工具在规划前、计划生成后、执行前和审批时复核 `write` / `owner`；任何权限撤销都会阻止写入，且写步骤始终需要单独审批。Demo 的创建/更新工单也需要审批，但批准后只在 AgentRun/Step 中生成 `SIM-*` 结果，不调用 Jira，不创建真实 ticket 或外部写操作。

## Demo 会话隔离与预算

- Conversation、AgentRun 和 Demo preference 保存 `sid` 与过期时间；查询必须同时匹配当前 Demo 用户和 token 中的 `sid`。
- 不同登录获得不同 `sid`，不能读取上一轮登录正文。过期 token、缺少 sid、猜测 UUID，或平台管理员通过普通 Run 详情访问临时正文时均返回 404，减少资源存在性泄露。
- Demo 模拟写操作只会在受指派平台管理员的待审批队列中出现。队列和审批返回会移除访客问题、Conversation、sid、trace、工具参数和完整结果，仅保留审批所需的模拟标识、run/approval ID、工具、状态、过期时间和 `SIM-*` 结果。
- Demo Feedback 必须先通过 Message 和 Conversation 归属校验，并随临时 Conversation 级联清理。
- 启动时清理过期临时数据，API 进程内按 `DEMO_CLEANUP_INTERVAL_SECONDS`（默认 30 分钟）周期清理；模型成本账本不随会话删除。
- 用户预算在模型调用前预留、完成后结算。交互请求达到 100% 即停止；已启动的异步任务最多透支配置比例，默认 20%，透支冲减次日额度。
- 聊天、Agent 路由/规划、eval、检索调试、Embedding、Reranker、OCR/Vision、Graph 抽取和重试统一经过 `ProviderGateway` 的 `preflight → reserve → generate|stream|invoke → settle|release` 生命周期；预算位于 resilience 外层。Turn/HTTP `Idempotency-Key` 写入 `CostAttribution.logical_request_key`，网关对同一逻辑键下的 purpose 调用派生稳定 `provider_call_id`/`reservation_id`，使超时重试可复用 ledger 行而非双计费。缺失 usage、Provider 错误与取消流按预留全额 fail-closed 结算；唯一例外是整次逻辑调用（含全部重试）的每次尝试都能证明没有产生计费工作——派发前被拦截（预算、熔断）、被供应商以拒绝类 4xx（400/401/403/404/413/422/429）直接拒绝、或收到无法解析为 JSON/SSE 的网关 HTML 维护/错误页（以正文判断，不看 Content-Type）——此时以 `provider_not_billed:<原因>` 零成本结算，按次/订阅计费路由也记 0；已向调用方输出过文字的流一律计费。网关页零成本是有意的判断：中转站没有返回模型输出；若中转站在这种页面背后仍向上游计费，以供应商账单为准。
- 预算预检使用独立短事务，`FOR UPDATE` 锁不会跨越路由或 Provider 网络调用；模型预留与结算继续使用独立事务。
- 锁顺序固定为平台、工作区、用户、cost entry，避免并发预算预留发生锁顺序反转。达到异步任务硬上限时任务失败，不提升部分完成的文档版本。
- Demo bootstrap 使用独立连接上的 PostgreSQL advisory lock 覆盖用户、工作区、KB、文档和入队 job 的完整 reconciliation；slug 归属冲突会 fail closed。

## 上传安全

当前已实现：

- 按扩展名限制上传类型，并用 magic bytes/UTF-8 解码或 DOCX/XLSX ZIP 结构识别实际类型；CSV 须为 UTF-8 或 GB18030；声明 MIME 与识别结果不一致时 fail closed（Windows 把 CSV 报为 `application/vnd.ms-excel`，按内容识别）。
- 按 `MAX_UPLOAD_BYTES` 限制单文件大小。
- 空文件拒绝。
- DOCX 与 XLSX 拒绝路径穿越、加密条目、嵌套压缩包，并限制条目数、解压后总大小和压缩比，防止常见压缩炸弹；XLSX 不执行宏与公式，只读取 Excel 保存时缓存的值。
- 内置扫描会拒绝 EICAR 测试签名；只有 `scan_status=clean` 的版本才进入后续解析与索引。
- 文件名在 API 边界经过 Unicode 规范化、目录段剥离和控制字符清理；中文展示名保存在数据库中，物理文件使用文档 ID 与版本号组成的不透明路径，不直接使用用户文件名。
- `DocumentAssetOut` 不返回内部 `file_path`。
- 文档解析失败会记录任务错误。

当前未实现或未声明生产级能力：

- 生产级杀毒引擎、签名更新、隔离区和人工复核流程；EICAR marker 不是通用杀毒。
- 递归扫描任意归档格式；当前只允许 DOCX、XLSX 并拒绝嵌套归档。
- 独立沙箱/容器级无执行权限和完整 CPU、内存、时长限制的解析 worker 验收。
- 对象存储级多租户隔离；当前仅使用 workspace/document 不透明目录。
- 上传文件加密存储。

因此不要把当前上传入口暴露给不可信公网用户。

## 密钥处理

- `.env.example` 不包含真实密钥。
- `GET /admin/settings` 只返回 `llm_api_key_set`、`embedding_api_key_set`、`rerank_api_key_set`；旧 `/settings` 只是临时的 admin-only 兼容别名。
- settings 更新接口当前不接收真实 API key 字段，真实密钥应通过环境变量配置。
- `app_settings.value` 使用可持久化字段白名单；运行时密钥在读取数据库配置后才从环境变量注入。
- `20260710_0008` 会直接从历史 JSONB 中删除密钥字段，不读取或复制密钥值。

不要把 `.env`、数据库连接串、模型 API key、JWT secret、上传目录中的敏感文件提交到仓库。

模型成本账本只记录 provider、model、purpose、token/字节计数和金额，不记录 prompt、回答正文或 API key。

## 审计覆盖

当前审计日志覆盖：

- 登录成功。
- 文档上传。
- 文档 reindex。
- 文档 reparse。
- 权限授予。
- 权限撤销。
- settings 更新。
- 用户创建、角色变更、密码重置和停用；审计不记录密码。
- Provider 连接与凭据变更。
- 个人/共享记忆创建、拒绝、单条删除和批量清空。
- 工作区创建、成员变更、AI 策略与预算操作。

审计日志字段包括 actor、action、resource type、resource id、metadata、created_at。

当前不作为本轮 Demo 完成标准的审计范围：

- 每次聊天。
- 每次检索调试。
- 文档下载或原始文件访问。
- KB 创建、修改、删除。

如要进入生产，应继续补齐 KB 生命周期和原始文件访问等高风险审计。

## 删除语义

- 删除文档会删除相关数据库依赖并尝试删除上传文件。
- reindex 会克隆当前版本并重建目标版本 chunk，不删除已被历史 citation 引用的旧版本 chunk。
- 删除 KB 会清理文档、评测、图谱、权限，以及范围包含该 KB 的全部会话、消息、引用和反馈，避免保留由已删除资料合成的内容。
- 删除单条记忆和清空个人记忆会物理删除对应 `Memory` 行。批量清空覆盖该用户全部 `global_private` 状态；审计只保留动作、scope、删除数量和时间，不保留记忆原文。
- “标记错误”会先计算带 scope/key/value 的 SHA-256 suppression 指纹，再清空原始 value。该不可逆指纹只用于阻止相同内容被自动重新学习，不进入 UI；普通删除不创建 suppression，允许以后明确学习相同事实。

当前界面对高风险操作分级确认：Provider 删除必须输入连接名称；API Key 删除、记忆清空、角色/权限变更使用普通确认；评测问题删除使用简短确认。确认请求进行中禁止关闭或重复提交。删除 KB 等未纳入本轮治理的操作仍需在生产化前补齐恢复策略。

## Provider 风险

启用真实外部模型 provider 时，问题、检索片段和上下文会发送给模型服务。企业文档场景下需要确认：

- provider 数据保留政策。
- 是否允许发送内部文档片段。
- 是否需要脱敏。入库前的本地脱敏（`pii-local-v2`）替换邮箱、手机号、IPv4、身份证号、“账号/联系人/地址：”后的内容，以及附近出现“卡/银行/card”等字样且通过 Luhn 校验的卡号。知识库所有者可维护脱敏白名单（公司邮箱域名、内网网段、服务电话、服务账号），平台管理员可设默认白名单；白名单内的企业联系方式不属于个人信息，原文进入片段和模型请求，其余照常替换，姓名和地址始终脱敏。白名单修改只对之后解析的版本生效，审计只记录条目数和摘要。
- 是否需要私有化模型或内网代理。
- 线上质量抽检（Q-12，默认关闭）。开启后，被抽中的回答及其引用片段会另外发给评测 judge 的供应商，这是聊天所用供应商之外的第二家。
  - 样本表只存脱敏后的问题和回答快照，引用只记片段 id 与内容哈希；
  - 样本保留 30 天，受理单未结案时一直保留；
  - 样本跨工作区，只有平台管理员能读。

`dev` provider 只适合本地验收，不代表真实模型效果。

受控 Beta 的首个正式接入目标是 OpenAI-compatible Provider；Ollama 是离线可选 Provider。其他代码适配器不等于已完成兼容性、成本和数据处理验收；真实 Provider staging smoke 仍必须使用独立凭据执行。

## 会话并发

聊天使用 PostgreSQL lease、heartbeat 和单调 fencing token，保证多 worker、多副本下同一 Conversation 只有一个 active turn。最终消息持久化在同一事务内验证 lease/fencing；进程内 `asyncio.Lock` 只减少本地竞争。需要用真实 PostgreSQL 并发测试持续验证过期租约、holder 切换和旧 worker 迟到写入。

本地隔离开发可使用 `admin@example.com` / `admin-demo-2026` 做管理验收，但它不是访客 Demo 账号，也不能暴露给访客。访客 Demo 必须使用独立普通用户凭据，并在部署或演示交付说明中传递；登录 UI 不显示凭据。任何联网或共享部署都必须替换所有默认密码。

## 生产前检查清单

- 修改默认管理员账号和密码。
- 访客 Demo 默认保持关闭；确需启用时使用独立凭据、受限预算和只读种子知识库。
- 使用强随机 `JWT_SECRET`。
- 关闭或收紧 `DEBUG`。
- 收紧 `CORS_ORIGINS`。
- 配置数据库强密码和最小权限账号。
- 配置 HTTPS 和反向代理。
- 配置上传目录权限和备份。
- 验证 Docker Compose 或目标部署环境。
- 验证真实 provider 的回答、引用和成本。
- 验证不同 Demo sid、过期 token、管理员 UUID 猜测和模拟 Agent 不产生真实外部写入。
- 补齐 KB 删除等尚未覆盖的高风险审计。
- 明确数据保留、备份、恢复和删除流程。
