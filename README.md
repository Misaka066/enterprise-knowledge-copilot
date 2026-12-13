# Enterprise Knowledge Copilot

**Evidence-verified enterprise RAG workbench, human-in-the-loop IT service agent, and closed-loop data & evaluation platform.**

面向企业内部文档的知识库问答与受控 IT 服务台工作台：统一入口自动路由知识问答与工单任务，融合高精度混合检索、断言级引用核验、四眼审批与外部写对账、双下游数据供给中台、多维隔离评测中台与全链路运维观测。

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)
![Next.js 16](https://img.shields.io/badge/Next.js-16-000000.svg)
![PostgreSQL pgvector](https://img.shields.io/badge/PostgreSQL-pgvector-336791.svg)

---

## 核心特性

### 1. 高精度混合检索底座
- **`pgvector` + 分权洁净中文全文检索**：语义召回结合 `weighted_clean` 分权 FTS（文件名/标题 `A`、正文 `B`、别名 `C`）与 Okapi BM25 同小节/同文档聚合。
- **自适应融合与可选精排**：默认采用带置信度封顶的凸组合融合（`convex`，`alpha=0.7`），支持切换 RRF；可选 Reranker 精排（默认候选池 `rerank_pool_size=24`、`heading_content` 标题上下文、`rrf_blend` 防误杀保护及失败自动降级）。
- **按需词法锚点扩展**：仅在多轮指代、记忆补全或纠错重查时触发，单轮简单问句零额外调用开销。

### 2. 断言级引用核验与可追溯交付
- **统一执行引擎 (`RagExecutionEngine`)**：串起查询改写、上下文预算打包、流式生成、Claim 级证据核验（支持独立 `verifier_model`）与最多一次有界纠错。
- **制度适用期与来源治理感知**：自动识别部分回答保留、引用版本过期与近似文件名冲突；提供正文引用双向高亮、抽屉上下文溯源与键盘步进，避免未确认内容被当作事实交付。

### 3. 统一工作台与高安全 IT Service Agent
- **单一入口自动路由**：知识问答与受控 IT 工单任务共用同一输入栏，支持通过 `ROUTER_*` 独立绑定本地 Ollama 轻量模型（密钥与熔断隔离）。
- **只读降级与四眼审批**：Planner 遇到模型拒答、非法 JSON 或越权工具时严格降级为只读 `search_knowledge`，绝不从非结构化文本正则推断写意图；写工单强制四眼审批（严禁自审；仅单人知识库唯一所有者降级为显式自审确认），支持幂等键执行与完整审计。
- **外部写对账与会话隔离**：外部写超时进入 `indeterminate` 态，前后端统一提示「请勿重复提交，等待管理员对账」，管理员通过只读对账接口收敛为 `reconciled_succeeded` 或 `reconciled_not_found`；多轮 `ConversationState` 仅采信已验证结构化工单结果，避免知识正文污染工单指代。

### 4. 数据中台（双下游供给闭环）与评测中台（多维隔离验收）
- **数据中台 (`/data`)**：
  - 顶部日常运维健康总览、文档质量/适用期治理、异步摄入任务无感轮询，以及「**数据供给**」双下游闭环视图。
  - **下游一（知识检索语料供给）**：冻结指定业务日的现行有效文档版本与向量空间身份，生成不可变知识快照供 RAG 对照与知识联动 Agent 评测只读消费。
  - **下游二（离线评测与回流供给）**：线上正常会话与有效反馈自动脱敏入池、草稿轮换、来源撤权实时隔离与失效草稿一键清理（`POST /data/supply/{kb_id}/repair-draft`）、正式验收资格预检（独立样本数、防开发集泄漏、核心集去重）与已发布评测包消费血缘追踪。
- **评测中台 (`/eval`)**：
  - 版本化评测流水线，支持 RAG、Agent 及混合题集的后台异步评测、横向任务对比（含 Delta 指标与可比性提醒）与离线模块回放。
  - **跨模型家族独立裁判 + 硬风险否决**：`process / result / expression` 三维评分叠加 `risk_pass` 确定性硬一票否决（含权限越界、未审批写操作、合成 Canary 泄漏扫描）。
  - **专项 Agent 验收能力**：支持外部写故障注入与只读对账验证（`before_commit` / `after_commit`）、红队安全评测、以及 `knowledge_mode="snapshot"` 快照绑定知识联动检索与引用核验；每条用例使用独立隔离夹具并自动回收，零污染源知识库。

### 5. 全链路运维观测、权限与成本治理
- **运维观测台 (`/admin/observability`)**：管理员专属执行链路瀑布图、RAG 阶段耗时与 TTFT 分布、Agent 工具耗时/成功率排行、主备 Failover 路由健康监控与 Demo 流量范围筛选；前后端双重强制隔离，普通成员与 Demo 访客不可读取耗时、步数或内部 Trace。
- **企业级治理与成本熔断**：知识库级细粒度权限与生效版本条件下推至检索 SQL；`Secure + HttpOnly + SameSite=Lax` Cookie + CSRF 防护；`ProviderGateway` 统一执行平台/工作区/单用户日预算预留、结算、80% 降级与 120% 熔断；PostgreSQL Lease + Fencing Token 防多副本并发写冲突；内置按 2 小时 `sid` 隔离的访客 Demo 沙箱与模拟工单。

---

## 系统架构

```mermaid
flowchart LR
  UI["Next.js 16 统一工作台（问答 / 数据中台 / 评测中台 / 运维观测）"] --> API["FastAPI API & SSE Gateway（Cookie+CSRF / Lease / 预算闸门）"]
  API --> Router["意图路由器（可独立绑定本地 Ollama）"]
  Router -->|知识问答| RAG["RagExecutionEngine（改写 / 预算打包 / 流式生成 / Claim 核验）"]
  Router -->|IT 任务| Agent["受控 IT Service Agent（只读降级 / 四眼审批 / 写对账状态机）"]
  RAG --> Ret["混合检索链路（pgvector + weighted_clean BM25 + Convex/RRF + Rerank）"]
  Agent -->|只读知识检索| Ret
  Ret --> PG[("PostgreSQL 16 + pgvector")]
  API --> Redis[("Redis 7（SSE 缓冲 / Arq 队列 / 熔断）")]
  Redis --> Worker["Arq 异步 Worker（文档摄入 / 知识图谱 / 采样轮换 / 隔离评测）"]
  Worker --> PG
  Data["数据中台双下游供给（冻结快照 + 脱敏样本池 / 撤权复验）"] --> PG
  Data -->|供给冻结快照与题集包| Eval["评测中台（跨家族裁判 / 故障对账 / 红队安全 / 离线回放）"]
  Eval --> Worker
  RAG --> GW["ProviderGateway（主备 Failover / 原子预算账本）"]
  Agent --> GW
  Eval --> GW
```

---

## 技术栈

| 层级 | 技术选型 |
|---|---|
| 后端框架 | Python 3.11+ · FastAPI · SQLAlchemy (`asyncpg`) · Alembic · Pydantic v2 |
| 检索与存储 | PostgreSQL 16 + `pgvector` + GIN FTS · Redis 7 · Arq |
| 前端工作台 | Next.js 16 (App Router / Standalone) · React 19 · TypeScript · Tailwind CSS · TanStack Query |
| 模型接入 | 统一 Provider 抽象（OpenAI-compatible / Ollama / 主备 Failover 链 / 可选 Reranker & MinerU） |
| 运维与可观测 | Docker Compose · Caddy · Prometheus · Grafana · Alertmanager · k6 |

---

## 快速开始

### 方式一：Docker Compose 一键启动（推荐）

```bash
git clone https://github.com/Misaka066/enterprise-knowledge-copilot.git
cd enterprise-knowledge-copilot

cp .env.example .env
# 默认使用离线 dev Provider 即可启动体验；接入真实模型请按需填写 LLM_* / EMBEDDING_*

docker compose up --build
```

附带监控栈（Prometheus + Grafana + Alertmanager）：

```bash
docker compose --profile observability up --build
```

启动完成后访问：
- **前端工作台**：`http://localhost:3000`
- **后端 API 文档**：`http://localhost:8000/docs`
- **健康与就绪检查**：`http://localhost:8000/health` · `http://localhost:8000/ready`
- **本地默认管理员**（仅限本机隔离开发环境）：`admin@example.com` / `admin-demo-2026`

> `migrate` 容器会在启动时自动执行 Alembic 迁移（含 `pgvector` 扩展与索引）并初始化管理员账号；若需要热重载开发模式，使用 `docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build`。

### 方式二：本地源码运行（自备 PostgreSQL + pgvector 与 Redis）

**后端**（使用 `uv` 与唯一锁文件 `backend/uv.lock`）：

```bash
cd backend
uv sync --locked
uv run alembic upgrade head
uv run python -m scripts.seed_admin
uv run uvicorn app.main:app --reload
# 另开终端启动异步 Worker
uv run arq app.worker.settings.WorkerSettings
```

**前端**（Node 22）：

```bash
cd frontend
npm ci
npm run dev
```

> **提示**：前端启用了 Next.js `output: "standalone"`，生产模式请使用 `frontend/Dockerfile` 或拷贝 `.next/static` 与 `public` 后执行 `node .next/standalone/server.js`，不要直接裸跑 `next start`。

---

## 核心配置速览

所有环境变量详见 [.env.example](.env.example) 与 [docs/configuration.md](docs/configuration.md)。常见关键参数默认值：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `VECTOR_TOP_K` / `KEYWORD_TOP_K` | `30` / `30` | 向量与关键词两路初筛候选数 |
| `FUSION_METHOD` / `FUSION_VECTOR_ALPHA` | `convex` / `0.7` | 检索融合策略（可选 `rrf`，`RRF_K=60`） |
| `FTS_INDEX_MODE` / `KEYWORD_SEARCH_MODE` | `weighted_clean` / `bm25_section` | 分权洁净 FTS 索引 + Okapi BM25 章节聚合 |
| `RERANK_PROVIDER` / `RERANK_POOL_SIZE` / `RERANK_TOP_K` | `none` / `24` / `8` | 可选精排；开启后自动送 24 条候选重排并保留 Top 8 |
| `MAX_GENERATION_CONTEXT_CHUNKS` | `6` | 进入生成 Prompt 的最大片段数 |
| `ROUTER_PROVIDER` / `ROUTER_MODEL` / `ROUTER_BASE_URL` | 空（继承主模型） | 意图路由独立模型配置（如绑定本地 Ollama 轻量模型，密钥隔离） |
| `ENABLE_QUERY_REWRITE` / `ENABLE_VERIFIER` | `true` / `true` | 多轮改写与 Claim 级证据核验开关 |
| `DEMO_BOOTSTRAP_ENABLED` / `DEMO_USE_REAL_PROVIDER` | `false` / `false` | 访客 Demo 自动引导及是否允许 Demo 走真实模型 |

---

## 仓库结构

```text
backend/          FastAPI 后端（api / agent / assistant / models / services / providers / ingestion / retrieval / rag / evaluation / observability / worker）
frontend/         Next.js 16 响应式工作台（工作台、知识库、文档、任务、图谱、数据中台、评测中台、运维观测台、治理设置）
docs/             架构、API、前端、配置、Demo、IT Agent、数据与评测中台、运维与安全文档
infra/            单机生产 Compose、Caddy、Prometheus/Grafana/Alertmanager、k6 压测与备份恢复脚本
mineru_service/   可选 MinerU 高精度 PDF 解析边车服务
scripts/          本地/CI 一键质量校验脚本（verify.ps1）
```

---

## 文档导航

| 文档 | 内容说明 |
|---|---|
| [docs/data-evaluation-platform.md](docs/data-evaluation-platform.md) | 数据中台双下游供给、知识快照、冻结评测集、故障/安全/快照 Agent 评测与自动回归 |
| [docs/it-service-agent.md](docs/it-service-agent.md) | 受控 IT 服务台 Agent 工具白名单、只读降级、四眼审批与外部写对账 |
| [docs/api.md](docs/api.md) | `/api/v1` 接口契约、权限边界与 SSE 事件协议 |
| [docs/configuration.md](docs/configuration.md) | 环境变量、运行时配置、Provider 主备链路与检索参数详解 |
| [docs/frontend.md](docs/frontend.md) | 前端信息架构、工作台交互与响应式设计说明 |
| [docs/demo-runbook.md](docs/demo-runbook.md) | 2 小时隔离访客 Demo 初始化与演练手册 |
| [docs/operations.md](docs/operations.md) | 单机生产部署、迁移、健康检查、备份恢复与故障排查 |
| [docs/security.md](docs/security.md) | 认证鉴权、KB 权限矩阵、上传安全与密钥治理 |
| [docs/architecture-governance.md](docs/architecture-governance.md) | 架构治理原则与模块边界 |
| [docs/adr/0001-ingestion-quality-governance.md](docs/adr/0001-ingestion-quality-governance.md) | ADR-0001：文档摄入质量治理决策 |

---

## 测试与质量检查

```bash
# 后端单元测试与静态检查
cd backend
PYTHONPATH=. uv run --locked pytest -q
uv run --locked ruff check app tests scripts alembic ../infra/scripts

# 可选：真实 PostgreSQL + pgvector 集成测试（需提供隔离测试库 URL，库名须包含 test）
TEST_PLATFORM_DATABASE_URL="postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/ekc_test" \
LLM_PROVIDER=dev EMBEDDING_PROVIDER=dev \
PYTHONPATH=. uv run --locked pytest tests/test_platform_postgres.py tests/test_evaluation_experiments_postgres.py tests/test_scheme_a_postgres.py -q

# 前端字体门禁、lint、单元测试、类型检查与生产构建
cd frontend
npm run verify
```

完整本地/CI 门禁脚本见 `scripts/verify.ps1` 与 `.github/workflows/quality.yml`。

---

## 已知边界与安全提示

- **默认关闭项**：`RERANK_PROVIDER=none`、`ENABLE_REGENERATE=false`、`ENABLE_AGENTIC=false`、`ENABLE_GRAPHRAG=false`、`MINERU_ENABLED=false`、`CLAMAV_ENABLED=false`（生产 Compose 开启）均为按需启用能力，接入外部服务前请先在隔离环境验证效果与成本。
- **离线验证与真实模型验收边界**：`dev` Provider 用于零费用跑通工程契约、权限隔离、故障注入与端到端链路，不代表真实云端模型的问答质量结论；正式质量验收需使用跨模型家族独立裁判并满足冻结题集门槛。
- **生产安全**：暴露至公网前务必关闭 `DEBUG`、替换默认 `JWT_SECRET` 与管理员密码，并配置 `PROVIDER_CREDENTIALS_ENCRYPTION_KEY`、`AGENT_EXECUTION_ENCRYPTION_KEY` 与日预算限额，详见 [SECURITY.md](SECURITY.md) 与 [docs/security.md](docs/security.md)。

---

## License

Released under the [MIT License](LICENSE).
