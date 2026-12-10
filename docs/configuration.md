# Configuration

配置分四层：

1. 环境变量和 `.env`：启动时读取，适合数据库、Redis、密钥、模型默认值和文件上传限制。
2. Provider 连接池：API Key 加密存入 `provider_connections`，工作区只引用连接 ID。
3. 运行时 settings：存入 `app_settings` 表，适合在页面里调整模型、检索参数和高级 RAG 开关。
4. 个人偏好：通过 `/users/me/preferences` 保存；Demo 偏好按 JWT `sid` 隔离并随会话过期。

工作区连接覆盖全局连接，全局连接覆盖旧 Provider 配置。页面保存的 API Key 使用 Fernet 加密且永不回传；环境变量连接保持只读兼容。

## 基础环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `POSTGRES_USER` | `postgres` | Compose 中 Postgres 用户 |
| `POSTGRES_PASSWORD` | `postgres` | Compose 中 Postgres 密码 |
| `POSTGRES_DB` | `ekc` | Compose 中数据库名 |
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@postgres:5432/ekc` | 后端数据库连接 |
| `REDIS_URL` | `redis://redis:6379/0` | Arq/Redis 连接 |
| `DEBUG` | `true` | 本机 demo 开关；`false` 时必须修改默认 JWT |
| `JWT_SECRET` | `change-me-in-prod` | JWT 签名密钥 |
| `PROVIDER_CREDENTIALS_ENCRYPTION_KEY` | 空 | 页面 Provider API Key 的 Fernet 主密钥；`DEBUG=false` 时必填 |
| `JWT_ALGORITHM` | `HS256` | JWT 算法 |
| `JWT_ISSUER` | `ekc-api` | JWT `iss`，解码时强制匹配 |
| `JWT_AUDIENCE` | `ekc-web` | JWT `aud`，解码时强制匹配 |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `1440` | token 有效期 |
| `AUTH_COOKIE_NAME` | `ekc_access` | 浏览器 HttpOnly 认证 Cookie |
| `CSRF_COOKIE_NAME` | `ekc_csrf` | double-submit CSRF Cookie |
| `CSRF_HEADER_NAME` | `X-CSRF-Token` | 非安全请求携带的 CSRF Header |
| `AUTH_COOKIE_SECURE` | 自动 | 未显式配置时 `DEBUG=false` 为 `true`，`DEBUG=true` 为 `false` |
| `LOGIN_RATE_WINDOW_SECONDS` | `300` | 登录失败计数窗口 |
| `LOGIN_RATE_ACCOUNT_LIMIT` | `5` | 单账号窗口内失败上限 |
| `LOGIN_RATE_IP_LIMIT` | `20` | 单 IP 窗口内失败上限 |
| `LOGIN_LOCK_SECONDS` | `300` | 超限后的临时锁定秒数 |
| `CHAT_TURN_LEASE_SECONDS` | `600` | PostgreSQL 会话轮次 lease 有效期 |
| `CHAT_TURN_LEASE_HEARTBEAT_SECONDS` | `30` | active turn 续租间隔 |
| `CHAT_EVENT_BUFFER_TTL_SECONDS` | `900` | Redis SSE 事件与 turn metadata 的保留秒数 |
| `CHAT_EVENT_BUFFER_POLL_SECONDS` | `0.25` | 跨 worker replay 与取消信号轮询间隔 |
| `DEMO_BOOTSTRAP_ENABLED` | `false` | 显式启用访客 Demo 幂等 bootstrap |
| `DEMO_EMAIL` | `demo@example.com` | Demo 普通用户邮箱；必须是响应 schema 可接受的有效地址 |
| `DEMO_PASSWORD` | 空 | Demo 登录密码；启用 bootstrap 时必须满足 12–128 字符策略 |
| `DEMO_SESSION_EXPIRE_MINUTES` | `120` | 每次 Demo 登录签发的 JWT `sid` 有效分钟数 |
| `DEFAULT_USER_DAILY_BUDGET` | `5.0` | 用户北京时间自然日默认模型预算；用户 override 为空时继承 |
| `USER_BUDGET_OVERDRAFT_PERCENT` | `20.0` | 已启动异步任务最多可使用的用户预算透支比例 |
| `UPLOAD_DIR` | `/data/uploads` | 上传文件目录 |
| `MAX_UPLOAD_BYTES` | `20971520` | 单文件最大字节数 |
| `ALLOWED_UPLOAD_EXTENSIONS` | `["pdf","docx","xlsx","csv","md","markdown","txt","png","jpg","jpeg","webp"]` | 允许上传的扩展名 |
| `CORS_ORIGINS` | `["http://localhost:3000","http://127.0.0.1:3000"]` | 前端允许来源 |
| `ADMIN_EMAIL` | `admin@example.com` | 首次 seed 的管理员邮箱 |
| `ADMIN_PASSWORD` | `admin-demo-2026` | 首次 seed 的管理员密码 |
| `NEXT_PUBLIC_API_BASE` | `http://localhost:8000/api/v1` | 前端构建时写入的后端 API base |

生产或局域网暴露前，至少要修改 `JWT_SECRET`、`ADMIN_EMAIL`、`ADMIN_PASSWORD`、数据库密码和 CORS 来源。若启用访客 Demo，还必须配置独立 Demo 密码、单用户预算和明确的数据保留策略。

Compose 只把 `NEXT_PUBLIC_API_BASE` 作为 frontend build arg 传入，不向 frontend 容器挂载包含后端密钥的 `.env`。修改该值后必须重新构建 frontend image；开发 Compose 仅把这个公开变量显式传给 dev server。

## 访客 Demo 与用户预算

Demo bootstrap 默认关闭。开启后 backend/worker 启动时幂等创建一个 `is_demo=true` 的普通用户、viewer Workspace membership、只读企业 IT 自助 KB 和 5 篇静态 Markdown 文档；稳定 slug、文件名与 checksum 用于判断是否复用或重新摄入。语料改编自采用 CC BY-SA 4.0 的 GitLab Handbook，并在仓库内保留来源归属。Demo 固定使用本地 `dev` generation/embedding Provider，不继承真实 Provider fallback 或凭据。

每次 Demo 登录生成随机 JWT `sid`。Conversation、AgentRun 和个人偏好写入相同 sid 与过期时间，读取时要求精确匹配 `user_id + sid`。启动流程和 worker 每小时清理过期数据，但成本账本保留。平台管理员没有目标 sid 时也不能通过应用 API 读取 Demo 正文。

用户预算使用 `(user_id, budget_date)` 唯一 bucket，与现有 reservation/settlement 成本账本共用计费记录。`users.daily_budget_override` 为 `null` 时继承 `DEFAULT_USER_DAILY_BUDGET`，`0` 表示暂停。交互请求达到 100% 后停止；已启动异步任务最多透支 `USER_BUDGET_OVERDRAFT_PERCENT`，透支作为次日 carry-in debt。前端只展示 80% warning 和 100% exhausted，不展示永久用量面板。

## 模型 Provider

| 变量 | 默认值 | 可选值 / 说明 |
|---|---|---|
| `LLM_PROVIDER` | `dev` | `dev`、`openai`、`ollama` |
| `LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容 base URL |
| `LLM_API_KEY` | 空 | LLM provider 密钥 |
| `LLM_MODEL` | `dev-llm` | LLM 模型名 |
| `LLM_MAX_OUTPUT_TOKENS` | `4096` | 新工作区默认输出上限；工作区可设 `256–16384` |
| `LLM_PRICING_MODE` | `catalog` | `catalog` 使用内置价格；`custom` 使用显式单价 |
| `LLM_INPUT_COST_PER_MILLION` | `0.0` | custom 模式每百万输入 token 美元单价 |
| `LLM_OUTPUT_COST_PER_MILLION` | `0.0` | custom 模式每百万输出 token 美元单价 |
| `LLM_CATALOG_PROVIDER_ID` | 空 | 公开价格目录中的供应商 ID；只允许同供应商精确匹配 |
| `ROUTER_PROVIDER` | 空 | 意图路由独立 Provider（`""` 继承主模型、`dev`、`openai`、`ollama`）；配置独立 Provider/URL 时不会透传主 LLM 密钥 |
| `ROUTER_BASE_URL` | 空 | 意图路由独立 base URL；`ollama` 留空默认 `http://localhost:11434` |
| `ROUTER_API_KEY` | 空 | 意图路由独立密钥（仅通过环境变量注入，接口只返回 `router_api_key_set`） |
| `ROUTER_MODEL` | 空 | 意图路由独立模型名；留空时继承主会话模型 |
| `EMBEDDING_PROVIDER` | `dev` | `dev`、`openai`、`ark_multimodal`、`ollama`、`local_bge` |
| `EMBEDDING_BASE_URL` | `https://api.openai.com/v1` | Embedding provider base URL；Ark 多模态向量使用 `https://ark.cn-beijing.volces.com/api/v3` |
| `EMBEDDING_API_KEY` | 空 | Embedding provider 密钥 |
| `EMBEDDING_MODEL` | `dev-embedding` | Embedding 模型名 |
| `EMBEDDING_DIM` | `1024` | 向量维度，必须与模型一致 |
| `EMBEDDING_CATALOG_PROVIDER_ID` | 空 | Embedding 价格目录供应商 ID |
| `RERANK_PROVIDER` | `none` | `none`、`dev`、`api`、`cohere`、`openai`、`local_bge` |
| `RERANK_BASE_URL` | `https://api.openai.com/v1` | Rerank provider base URL |
| `RERANK_API_KEY` | 空 | Rerank provider 密钥 |
| `RERANK_MODEL` | `bge-reranker-v2-m3` | Rerank 模型名 |
| `RERANK_CATALOG_PROVIDER_ID` | 空 | Reranker 价格目录供应商 ID |

切换 embedding 模型时要同步修改 `EMBEDDING_DIM` 并重建索引。常见维度：`bge-m3=1024`、`text-embedding-3-small=1536`、`text-embedding-3-large=3072`。火山方舟有两条不同通道：Coding Plan 记忆增强使用 `openai` 协议、`https://ark.cn-beijing.volces.com/api/coding/v3`、模型名 `doubao-embedding-vision` 和 1024 维；应用识别该官方地址后会在 `/embeddings` 请求中显式传递 `dimensions=1024`，避免服务端默认返回 2048 维。标准按量 Ark 使用 `ark_multimodal` 协议、`https://ark.cn-beijing.volces.com/api/v3`、版本化模型 `doubao-embedding-vision-251215`，最高 2048 维并支持降至 1024。两条通道必须建立为独立连接，不得混用 Base URL 或计价。

## 检索与 RAG 开关

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VECTOR_TOP_K` | `30` | 向量检索候选数 |
| `KEYWORD_TOP_K` | `30` | 关键词检索候选数 |
| `RRF_K` | `60` | RRF 融合平滑常量 |
| `RERANK_TOP_K` | `8` | 重排后保留数量 |
| `RERANK_POOL_SIZE` | `24` | 交给重排序的每查询候选池大小（仅在 `RERANK_PROVIDER!=none` 时生效；设 `0` 表示沿用 `RERANK_TOP_K`） |
| `RERANK_INPUT` | `heading_content` | 精排输入格式：`heading_content`（拼入章节标题路径，避免短片段脱离上下文）或 `content`（仅正文） |
| `RERANK_FUSION_MODE` | `rrf_blend` | 精排结果合并模式：`rrf_blend`（重排排名与融合排名按 RRF 结合，防通用重排器误杀高 IDF 精确命中）或 `replace`（纯重排分覆盖） |
| `FTS_INDEX_MODE` | `weighted_clean` | FTS 索引模式：`weighted_clean`（去 320 字共享摘录，文件名/标题 `A`、正文 `B`、别名 `C` 分权）或 `legacy_contextual` |
| `KEYWORD_SEARCH_MODE` | `bm25_section` | 词法排序模式：`bm25_section`（GIN 粗召回 + 满池高 IDF 稀有词补查 + 单次 SQL DF/IDF 统计 + Okapi BM25 章节/文档聚合）或 `legacy_ts_rank` |
| `KEYWORD_SECTION_WEIGHT` | `0.35` | 同小节共现聚合权重（`0.0–0.8`），越大越偏重同小节跨段多词命中 |
| `KEYWORD_DOC_WEIGHT` | `0.12` | 同文档跨子标题弱权重共现（`0.0–0.3`），弥补单块兄弟小节无法被同小节聚合覆盖的盲区 |
| `EMBEDDING_CONTEXT_MODE` | `legacy_excerpt` | 向量输入上下文模式：`legacy_excerpt`（默认，保留 320 字文档开头摘录，在混合检索下为跨语种/口语查询的深层小节提供文档主题锚点且兼容存量指纹；真实 1024d DashScope 58 题 A/B 中 Hybrid MRR 达 `0.9353` vs `0.9216`）或 `clean_heading`（仅保留文件名+标题路径+页码+可选 LLM 背景，纯向量检索更优且节省 28%–57% 向量化字符） |
| `ENABLE_LEXICAL_ANCHOR_EXPANSION` | `true` | 启用后在已有规划（历史追问/记忆/多跳）或纠错重检索阶段注入按查询动态排序的受控 `<kb_catalog>` 生成 `<= 4` 词领域锚点，仅路由至词法路；单轮简单题零额外调用 |
| `ENABLE_QUERY_REWRITE` | `true` | 启用查询改写 |
| `ENABLE_VERIFIER` | `true` | 启用答案校验 |
| `ENABLE_LLM_CONTEXTUALIZER` | `false` | 摄入时用 LLM 生成 chunk 上下文 |
| `ENABLE_AGENTIC` | `false` | 启用统一执行引擎内的高级 corrective/agentic 策略；关闭时回退传统检索 |
| `ENABLE_GRAPHRAG` | `false` | 聊天时用图谱证据增强召回 |
| `GRAPH_AUTO_BUILD` | `false` | 文档索引完成后自动刷新 KB 图谱 |
| `GRAPH_AUTO_BUILD_DEBOUNCE_SECONDS` | `15` | 连续摄入触发自动构图时的合并等待秒数 |
| `GRAPH_MAX_ENTITIES_PER_KB` | `50000` | GraphRAG Beta 实体规模上限，超限自动降级 |
| `GRAPH_MAX_RELATIONS_PER_KB` | `200000` | GraphRAG Beta 关系规模上限，超限自动降级 |
| `GRAPH_QUERY_RELATION_LIMIT` | `2000` | 每跳服务端关系查询上限 |
| `ENABLE_REGENERATE` | `false` | 校验不达标时尝试重生成 |
| `MAX_GENERATION_CONTEXT_CHUNKS` | `6` | 生成答案时最多使用的检索命中 chunk 数 |
| `NEIGHBOR_EXPANSION_CHUNKS` | `0` | 重排后为最强命中补充的同章节相邻片段总数（0 关闭，最大 20）；邻段走独立补充名额，不挤掉检索命中，受总提示词 Token 预算限制 |

所有聊天都经过统一 `RagExecutionEngine`。`ENABLE_AGENTIC=false` 只关闭高级 corrective/agentic 策略并回退传统检索，不代表 Agentic execution engine 未接入主链路。`ENABLE_GRAPHRAG`、`ENABLE_LLM_CONTEXTUALIZER`、`ENABLE_REGENERATE` 同样默认关闭，以保持本机 demo 成本和延迟可控。

确定性 retrieval acceptance 使用 `EMBEDDING_PROVIDER=dev`、`RERANK_PROVIDER=dev`，不调用外部服务或产生费用；它通过上传文档的 `parse-preview` 动态取得 chunk ID，再以 `top_k=2`、`run_generation=false` 执行三条真实查询。

## 解析、多模态和成本

| 变量 | 默认值 | 说明 |
|---|---|---|
| `CHUNK_MAX_TOKENS` | `500` | 单个 chunk 的 token 上限（结构边界优先：标题/块类型/表格边界始终不跨界合并） |
| `CHUNK_OVERLAP_TOKENS` | `80` | 同一小节超长切分时的句级受控重叠目标（默认 ≤80 token，硬上限 ≤ 片段上限一半且吸收极短尾残片；跨小节不重叠，`bm25_section` 章节聚合按偏移去重重叠区） |
| `EMBED_BATCH_SIZE` | `64` | embedding 批量大小。部分端点单次上限更低，适配器会自动拆分请求：火山方舟 Coding 端点每次 8 条，阿里云百炼兼容模式（路径 `/compatible-mode/v1`）每次 10 条，同时显式传入 `EMBEDDING_DIM` 作为 `dimensions` |
| `PARSER_PROFILE` | `auto` | 平台设置未指定 `parser_profile` 时新上传版本的解析方案；可选 `auto`、`fast`、`balanced`、`high_accuracy`、`mineru_pipeline`、`mineru_vlm`。`auto` 的本地路径按 `balanced` 解析 |
| `MINERU_ENABLED` | `false` | 是否启用独立 MinerU 解析服务；关闭时自动路由会降级到 PyMuPDF |
| `MINERU_SERVICE_URL` | `http://mineru:8090` | 独立 MinerU 服务的内部地址 |
| `MINERU_BACKEND` | `pipeline` | MinerU 服务使用本地 `pipeline` 或 `remote` 后端 |
| `MINERU_REMOTE_URL` | 空 | `remote` 后端的 VLM 服务地址，必须显式配置 |
| `MINERU_REQUEST_TIMEOUT_SECONDS` | `900` | 单个 MinerU 任务最长等待时间 |
| `MINERU_MAX_PAGES_PER_DOCUMENT` | `500` | 单文档最大解析页数 |
| `MINERU_MAX_CONCURRENT_JOBS` | `1` | MinerU 服务并发任务上限 |
| `PDF_PREFLIGHT_*` | 见 `.env.example` | 预扫描低文本、乱码、视觉面积、双栏和重复页眉页脚阈值 |
| `PARSE_QUALITY_*` | 见 `.env.example` | 质量门禁阈值与页覆盖/文本一致性/结构/置信度权重 |
| `VISION_PROVIDER` | `dev` | `dev`、`openai`、`api` |
| `OCR_PROVIDER` | `dev` | `dev`、`openai`、`api` |
| `ENABLE_VISION_FALLBACK` | `false` | 启用 Vision/OCR 异步增强 |
| `RAW_DOCUMENT_TRUSTED_BOUNDARY` | `false` | 仅当 Vision/OCR 位于自托管可信解析边界时设为 `true`；否则原始图片/PDF 不会发送给 Provider |
| `CLAMAV_ENABLED` | `false` | 启用内部 ClamAV INSTREAM 扫描；Compose 环境固定为 `true` |
| `CLAMAV_HOST` | `clamav` | 内部 clamd 主机名 |
| `CLAMAV_PORT` | `3310` | clamd TCP 端口 |
| `CLAMAV_CONNECT_TIMEOUT_SECONDS` | `3` | 扫描器连接超时；超时后文件保持 pending |
| `CLAMAV_SCAN_TIMEOUT_SECONDS` | `60` | 单文件扫描超时；超时不得降级为 clean |
| `MAX_VISION_CALLS_PER_DOCUMENT` | `4` | 单文档最多 Vision 调用次数 |
| `MAX_DAILY_MODEL_COST` | `0.0` | 北京时间自然日生成成本硬上限；`0.0` 表示禁用预算控制 |

预算启用后，聊天、Agent 路由/自检、Verifier、生成评测、检索调试、GraphRAG 抽取、Contextualizer、Vision/OCR、Embedding 与 Reranker 都通过 `ProviderGateway` 执行 `preflight → reserve → generate|stream|invoke → settle|release`，并在 PostgreSQL 中原子预留最坏成本。预算包装位于 resilience 外层，因此一次逻辑调用的内部重试只预留和结算一次，而每次真实 Provider 尝试仍独立计量。调用上下文包含稳定的 `provider_call_id`、`reservation_id` 以及 workspace/user/purpose/request 归因；重复 reserve 还必须匹配请求指纹。HTTP `Idempotency-Key` 只负责 assistant/chat producer 去重，不作为多个合法 Provider 调用的全局唯一键。Embedding/Reranker 的当前 Provider 协议不返回 usage，因此按保守预留结算；没有 usage、请求异常、流取消或 15 分钟超时的预留同样按完整预留额计费，避免并发或进程崩溃导致少计。例外（收尾批次）：一次逻辑调用的每次尝试都可证明未产生计费工作（派发前拦截、拒绝类 4xx：400/401/403/404/413/422/429、网关 HTML 维护页）时零成本结算（按次/订阅计费路由同样记 0），`charge_reason` 记为 `provider_not_billed:<原因>`；408/409/499 等其他 4xx 仍全额计费。OpenAI 兼容适配器按正文而不是 Content-Type 判断：正文能解析成 JSON 或 SSE 就是回答（即使被标成 `text/html`），开头是 HTML 文档（可带 BOM/空行）才算网关页；非 JSON、错误 JSON 体、没有任何 SSE 事件或带 `error` 事件的流都视为 Provider 失败（HTML 页面按 503 同等重试/熔断/切换备用），不再当成空回答。忽略 `stream: true`、直接返回一整个 JSON 补全的中转站按一次性回答处理。

`catalog` 模式只支持内置价格表中的模型（包括 `text-embedding-3-small` 与 `text-embedding-3-large`）。使用其他 OpenAI-compatible 生成、Embedding 或 Reranker 模型时必须切到 `custom`，并为输入和输出配置大于零的单价；否则预算调用会拒绝执行，避免漏记成本。

## 线上质量抽检（Q-12）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `QUALITY_SAMPLING_ENABLED` | `false` | 开启后，worker 每天 01:40（北京时间）从前一天的回答中抽样打分 |
| `QUALITY_SAMPLE_RATE` | `0.01` | 抽样比例（D-08）；按消息 id 哈希选取，重跑同一天不会重复抽 |
| `QUALITY_SAMPLE_DAILY_CAP` | `20` | 每天最多抽几条（D-08） |
| `QUALITY_SAMPLE_MIN_SCORE` | `0.5` | 忠实度或引用支持低于此值、或被判为答非所问时，自动开受理单 |
| `QUALITY_SAMPLE_RETENTION_DAYS` | `30` | 样本保留天数（D-11）；受理单未结案时一直保留，结案后再保留同样天数 |

- 抽样范围：只抽带引用的回答，演示会话不抽。
- 打分：由离线评测的 judge（`EVAL_JUDGE_*`，必须已配置价格）打分。judge 与平台回答模型属于同一家族时（例如都是 DeepSeek），本次跳过，返回 `judge_not_independent`。

设置 `EVAL_JUDGE_CONNECTION_ID` 和 `EVAL_JUDGE_MODEL` 可选择数据库中的 ready Judge 连接及对应 approved 报价，凭据通过现有 vault 解析；身份、价格及模型在任务提交和执行时共同冻结。该连接不可用、价格缺失或身份漂移时停止评测，不降级为其他连接。新 ID 为空时保留已有 `EVAL_JUDGE_PROVIDER/BASE_URL/API_KEY` 的环境配置行为。

专用真实模型验收使用 `scripts.acceptance_runner`，默认只读预检；`--prepare` 为实际用户幂等创建固定 evaluation 工作区与5 USD累计护栏，`--execute` 才串行摄入、试运行、完整RAG及沙箱Agent合同。费用沿用现有账本，跨日、重启和重跑不重设cap；未决或不明费用停止后续调用，完成任务只可在冻结执行身份一致时复用。需 `parser_profile=fast`、关闭视觉/GraphRAG/模型回退、正的 `EVAL_MAX_COST_USD`、真实用户owner/AI消费权限，以及所有实际模型的批准报价。命令与当前预检；该CLI从源码环境运行，生产运行镜像不包含研究执行脚本。
- 记录：样本存脱敏快照和各项分数，引用证据只记片段 id 与内容哈希。
- 低分处理：开一张 `source_kind=quality_sample` 的受理单，没有反馈记录。
- 查询：平台管理员可调用 `GET /admin/quality-samples` 查看样本。
- 费用：judge 调用计入全局账本。每条样本的 judge 调用次数约为断言数加上引用条数，再加 1。

## 运行时 settings

`GET /admin/settings` 和 `PUT /admin/settings` 只允许平台 admin 调用。旧 `/settings` API 仍作为 deprecated admin-only alias 保留一个发布周期；个人 `/settings` 页面使用独立的偏好接口，不读取平台模型配置。支持字段：

```text
llm_provider, llm_base_url, llm_model,
llm_connection_id, llm_max_output_tokens, llm_pricing_mode,
llm_input_cost_per_million, llm_output_cost_per_million,
embedding_connection_id, embedding_provider, embedding_base_url, embedding_model,
vector_top_k, keyword_top_k, rrf_k, rerank_top_k,
rerank_connection_id, rerank_provider, rerank_base_url, rerank_model,
enable_query_rewrite, enable_verifier, enable_llm_contextualizer,
enable_agentic, enable_graphrag, graph_auto_build, enable_regenerate,
parser_profile, vision_connection_id, ocr_connection_id,
vision_provider, ocr_provider, enable_vision_fallback,
max_vision_calls_per_document, max_generation_context_chunks,
neighbor_expansion_chunks, max_daily_model_cost
```

`GET /admin/settings` 还返回只读的 `budget_date`、`daily_model_cost_spent`、`daily_model_cost_reserved`、`daily_model_cost_remaining`。

`embedding_dim` 不能通过 settings 更新，避免运行时把已有向量维度改坏。需要切换维度时，应修改环境变量、重启服务并执行 reindex。

## IT 服务台 Agent

IT 服务台 Agent 的工具提供方只在进程启动时从环境变量读取，不会通过 `/admin/settings` 写入数据库或返回凭据。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `AGENT_TOOL_TIMEOUT_SECONDS` | `10` | 单次检索或工单工具调用的超时秒数 |
| `AGENT_EXECUTION_ENCRYPTION_KEY` | 空 | 生产必填的 Fernet URL-safe base64 密钥；用于加密待审批的写操作载荷，不写入 settings 或数据库明文 |
| `TICKET_PROVIDER` | `local` | `local` 使用本地 `service_tickets` 表；`jira` 启用 Jira REST Adapter |
| `JIRA_BASE_URL` | 空 | Jira 实例根地址；仅 `TICKET_PROVIDER=jira` 时必填 |
| `JIRA_API_TOKEN` | 空 | Jira API token，只能放在环境变量或密钥管理系统 |
| `JIRA_EMAIL` | 空 | Jira Cloud Basic Auth 所需邮箱；为空时使用 Bearer token |
| `JIRA_PROJECT_KEY` | `IT` | 创建工单时的 Jira project key |

Agent 只允许 `search_knowledge`、`get_ticket`、`create_ticket`、`update_ticket` 四种工具。后两种不会在计划阶段执行，必须由创建该任务的用户通过审批接口确认。工具参数和结果写入审计前会递归脱敏 `token`、`secret`、`api_key`、`authorization`、`email`、`password`、`credential`、`cookie`、`session` 字段。待审批写载荷会以该环境密钥加密；成功、拒绝或失败后立即删除密文。开发模式未设置该变量时会从 `JWT_SECRET` 派生独立密钥，生产环境缺失时拒绝创建写操作。

## 工作区 AI 治理

知识库必须属于工作区；工作区成员角色为 `owner`、`admin`、`member`、`viewer`。每个工作区可配置日预算、主/备用连接、模型、上下文窗口和最大输出。默认最大输出为 4096 token，均衡/高质量预设分别为 4096/8192，安全硬上限为 16384。预算达到 80% 时切换备用连接，达到 120% 时熔断模型调用；管理员可填写原因后临时恢复至当日结束。

## Provider 连接池与密钥

平台管理员可在“AI 设置 → 模型连接”创建 OpenAI-compatible、Ollama、Cohere、本地 BGE 或演示连接。受控 Beta 的正式支持面先收敛为一个 OpenAI-compatible Provider；Ollama 作为离线可选 Provider，其他适配器属于代码兼容面，不代表已完成 staging、成本和数据处理验收。数据库只保存 `v1:` 前缀的 Fernet 密文与末四位提示；列表、检测、审计、SSE 和日志均不返回明文。生产环境必须配置 `PROVIDER_CREDENTIALS_ENCRYPTION_KEY`，本地 debug 可从 `JWT_SECRET` 派生开发密钥。

环境变量生成、Embedding 和 Reranker 配置会在 Backend 与 Worker 每次启动时幂等同步为只读“部署环境”连接，环境变量中的密钥不会复制进数据库。配置或 Key 变化会使连接回到 `untested`；未变化的 `ready` 状态会保留。数据库连接池中的其他供应商和 Workspace 显式选择不会被环境同步覆盖。

连接健康状态与模型目录状态分别记录。连接检测分为不付费的 metadata 发现和显式 live 验证；创建连接、替换 API Key 或修改 Provider 地址时自动发现一次，普通页面加载不访问供应商。兼容服务没有 `/models` 时标记目录 `unsupported`，不会被误判为不兼容，也不会清空旧目录或已验证模型。管理员可手工刷新目录，或填写具体模型执行一次最小 live 调用；live 只追加真实验证模型，Embedding 同时核对维度，且可能计费。演示连接和只读部署环境连接不支持目录发现，只展示配置模型。

`assistant_entry_mode` 仅作为发布期兼容字段保留；当前前端始终使用统一 Composer，不再恢复“问知识 / 办任务”双入口。用户可通过个人偏好控制是否常驻显示本轮 `handling` 选择器，显式覆盖只影响下一轮且不会放宽知识库权限或写工具审批。

## 价格目录与审批

`models.dev` 每日只同步为价格候选，模型调用不会直接访问第三方目录。候选必须按 `catalog_provider_id + model + capability` 完全匹配并由平台管理员批准；其他渠道的同名模型不会自动套价。CNY 等非 USD 价格批准时必须填写 USD 汇率。预算账本统一使用 USD，并在每条成本记录中快照 Quote、计费模式、成本依据和单价。

支持 `per_token`、`per_request`、`subscription`。订阅模式必须配置影子请求价，该金额仅用于预算保护，不代表供应商发票。现有 `LLM_PRICING_MODE` 保留为无连接旧配置的兼容路径。

聊天提示词默认上限为 6000 token，依次保留系统指令、当前问题、最多 600 token 的响应偏好、最多 12 条/1500 token 的会话历史和按重排分数装入的证据。查询规划使用独立的 800 token 历史上限；高置信工作区事实只在问题包含相关实体或指代时帮助补全检索查询，不作为可直接断言的回答证据。

自动记忆使用受限白名单提取：只接受响应语言/格式偏好，以及以“项目/系统/资产/工单：”明确声明的事实。它拒绝令牌、密码、Cookie、邮箱、手机号、身份证件、联系方式和提示词/指令形态；不会把模型输出作为记忆来源。个人记忆跨工作区私有；项目记忆在工作区共享。偏好长期有效并只影响回答语言或格式；置信度不低于 0.8 的事实默认 30 天过期，并只作为检索和只读 Agent 规划提示。包含“可能/大概/似乎/暂定”的低置信事实 7 天过期，但不进入模型上下文。只有工作区 `owner/admin` 或平台管理员能自动创建、标错或删除共享记忆；普通成员声明的事实不会进入共享规划上下文。同一工作区/记忆键通过事务级锁串行更新。`GET /memories` 默认只显示 active 记录；普通删除与个人批量清空物理删除原文，审计仅保存 scope、数量和时间。标记错误会清空原文并保留不可逆 suppression 指纹，以阻止相同值被自动重新学习。记忆读取失败会降级为空上下文，不回滚已经完成的聊天或 Agent 核心结果；记忆不会单独触发或补全写工具。

执行 `alembic upgrade head` 时，既有知识库会迁移到其 KB owner 的显式 `personal` 工作区，已有 KB 授权对象同步成为该工作区成员；无 owner 的历史 KB 进入仅平台管理员可处理的 `Legacy` 工作区。迁移不会删除原始 KB 权限，工作区成员资格只是第一层边界。

## 本地裸跑与 Compose 的 host 差异

Compose 内部使用服务名：

```text
DATABASE_URL=postgresql+asyncpg://postgres:postgres@postgres:5432/ekc
REDIS_URL=redis://redis:6379/0
```

本机裸跑后端时要改成 localhost：

```text
DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/ekc
REDIS_URL=redis://127.0.0.1:6379/0
```

## 验证配置

```powershell
cd backend
.venv/Scripts/python -m scripts.runtime_check
```

如果前端不在默认 3000 端口：

```powershell
$env:FRONTEND_URL = "http://127.0.0.1:3001"
.venv/Scripts/python -m scripts.runtime_check
```

当前工程闭环的环境、revision、结果和限制统一见 验收报告。OpenAI-compatible、Ollama 等真实连接仍需按各自模型与价格配置单独验收。

企业版 `DEMO_ACCESS_ENABLED` 未设置时开发允许/生产拒绝，显式值优先。生产Compose明确关闭访问和bootstrap；关闭后已有Demo Bearer/Cookie同样无法认证。bootstrap与访问开关冲突启动失败。生产关闭API文档注册。详情见上线清理。
