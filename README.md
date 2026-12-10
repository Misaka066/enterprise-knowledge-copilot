# Enterprise Knowledge Copilot

**Evidence-verified enterprise RAG workbench & human-in-the-loop IT service agent.**  
面向企业内部文档的知识库问答与受控 IT 服务台工作台：统一入口自动路由知识问答与工单任务，融合混合检索、断言级引用核验、四眼审批、成本治理与数据评测中台。

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)
![Next.js 16](https://img.shields.io/badge/Next.js-16-000000.svg)
![PostgreSQL pgvector](https://img.shields.io/badge/PostgreSQL-pgvector-336791.svg)

---

## 核心特性

- **高精度混合检索底座**
  - `pgvector` 语义召回 + `weighted_clean` 分权中文全文索引（文件名/标题 `A`、正文 `B`、别名 `C`）+ Okapi BM25 同小节/同文档聚合。
  - 默认采用带置信度封顶的凸组合融合（`convex`，`alpha=0.7`），并支持切换 RRF；提供可选 Reranker 精排（默认候选池 `rerank_pool_size=24`、`heading_content` 标题上下文、`rrf_blend` 防误杀保护及失败自动降级）。
  - 支持按需词法锚点扩展（仅在多轮指代、记忆或纠错重查时触发，单轮简单题零额外调用）。
- **断言级核验与可追溯交付**
  - 统一 `RagExecutionEngine` 串起规划改写、上下文预算打包、流式生成、Claim 级证据核验（支持独立 `verifier_model`）与有界纠错。
  - 自动识别部分回答保留、来源版本过期与近似文件名冲突；前端采用「同槽位阶段进度 + 命中文档预告 + 核验后轻落位」体验，内置一键复制（整段回答与代码块）、正文引用双向高亮及抽屉键盘上下步进。
- **统一工作台与四眼审批 IT Agent**
  - 知识问答与受控 IT 工单任务共用同一输入栏，由意图路由自动判定（支持通过 `ROUTER_*` 独立绑定本地 Ollama 小模型，实现密钥与熔断隔离）。
  - 所有外部/工单写操作强制经过四眼审批（严禁自审；仅单人知识库唯一所有者降级为显式自审确认），支持幂等执行与完整审计追踪。
- **企业级权限、成本与会话治理**
  - 知识库级细粒度权限与生效版本条件下推至检索 SQL；`Secure + HttpOnly + SameSite=Lax` Cookie + CSRF 防护。
  - `ProviderGateway` 统一封装所有模型调用的预算预检、原子预留、结算与释放，支持平台/工作区/单用户日限额、80% 降级与 120% 熔断。
  - PostgreSQL Lease + Fencing Token 防多副本并发写冲突；SSE 协议支持单调序号、断线重放与实时中止；内置按 2 小时 `sid` 隔离的访客 Demo 沙箱。
- **文档摄入与评测中台**
  - 异步文档摄入流水线（Arq + Redis）：版本原子晋升、多格式解析（Markdown/PDF/DOCX/TXT）、脱敏白名单、可选 Vision/OCR 与 MinerU 边车、可选有界 GraphRAG。
  - 知识快照、冻结评测集、RAG/Agent 后台评测与离线模块回放。

---

## 系统架构

```mermaid
flowchart LR
  UI["Next.js 16 统一工作台<br/>问答 · 引用抽屉 · 审批 · 评测 · 治理"] --> API["FastAPI API / SSE Gateway<br/>Cookie+CSRF · Lease · 预算闸门"]
  API --> Router["意图路由器 (purpose=router)<br/>可独立绑定本地 Ollama 小模型"]
  Router -->|知识问答| RAG["RagExecutionEngine<br/>改写 · 预算打包 · 流式生成 · Claim 核验"]
  Router -->|IT 任务| Agent["受控 IT Service Agent<br/>工具白名单 · 四眼审批 · 幂等工单"]
  RAG --> Ret["混合检索链路<br/>pgvector + weighted_clean BM25 + Convex/RRF + 可选 Rerank"]
  Ret --> PG[("PostgreSQL 16 + pgvector")]
  API --> Redis[("Redis 7<br/>SSE 缓冲 · Arq 队列 · 熔断")]
  Redis --> Worker["Arq 异步 Worker<br/>文档解析 · 切片嵌入 · 图谱 · 评测"]
  Worker --> PG
  RAG --> GW["ProviderGateway<br/>OpenAI 兼容 / Ollama / 预算账本"]
  Agent --> GW
```

---

## 技术栈

| 层级 | 技术选型 |
|---|---|
| 后端框架 | Python 3.11+ · FastAPI · SQLAlchemy (asyncpg) · Alembic · Pydantic v2 |
| 检索与存储 | PostgreSQL 16 + `pgvector` + GIN FTS · Redis 7 · Arq |
| 前端工作台 | Next.js 16 (App Router / Standalone) · React 19 · TypeScript · Tailwind CSS · TanStack Query |
| 模型接入 | 统一 Provider 抽象（OpenAI-compatible / Ollama / 火山方舟多模态 / 可选 Reranker & MinerU） |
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
- **本地默认管理员**（仅限本机开发环境）：`admin@example.com` / `admin-demo-2026`

> `migrate` 容器会在启动时自动执行 Alembic 迁移（含 `pgvector` 扩展与索引）并初始化管理员账号；若需要热重载开发模式，使用 `docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build`。

### 方式二：本地源码运行（自备 PostgreSQL+pgvector 与 Redis）

**后端**（使用 `uv` 与锁文件 `backend/uv.lock`）：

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

> **提示**：前端启用了 Next.js `output: "standalone"`，生产环境请使用 `frontend/Dockerfile` 或拷贝 `.next/static` 与 `public` 后通过 `node .next/standalone/server.js` 启动，不要直接运行 `next start`。

---

## 核心配置速览

所有环境变量见 [.env.example](.env.example) 与 [docs/configuration.md](docs/configuration.md)。常见关键参数默认值：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `VECTOR_TOP_K` / `KEYWORD_TOP_K` | `30` / `30` | 向量与关键词两路初筛候选数 |
| `FUSION_METHOD` / `FUSION_VECTOR_ALPHA` | `convex` / `0.7` | 检索融合策略（可选 `rrf`，`RRF_K=60`） |
| `FTS_INDEX_MODE` / `KEYWORD_SEARCH_MODE` | `weighted_clean` / `bm25_section` | 分权洁净 FTS 索引 + Okapi BM25 章节聚合 |
| `RERANK_PROVIDER` / `RERANK_POOL_SIZE` / `RERANK_TOP_K` | `none` / `24` / `8` | 可选精排；开启后自动送 24 条候选进重排并保留 Top 8 |
| `MAX_GENERATION_CONTEXT_CHUNKS` | `6` | 进入生成 Prompt 的最大片段数 |
| `ROUTER_PROVIDER` / `ROUTER_MODEL` / `ROUTER_BASE_URL` | 空（继承主模型） | 意图路由独立模型配置（如配 `ollama` + `qwen3:4b` 本地小模型，不透传主密钥） |
| `ENABLE_QUERY_REWRITE` / `ENABLE_VERIFIER` | `true` / `true` | 多轮改写与 Claim 级证据核验开关 |
| `DEMO_BOOTSTRAP_ENABLED` / `DEMO_USE_REAL_PROVIDER` | `false` / `false` | 访客 Demo 自动引导及是否允许 Demo 走真实模型 |

---

## 仓库结构

```text
backend/          FastAPI 后端（api / models / services / providers / ingestion / retrieval / rag / evaluation / worker）
frontend/         Next.js 16 响应式工作台（工作台、知识库、文档、任务、图谱、数据中台、评测中台、治理设置）
docs/             架构、API、前端、配置、Demo、IT Agent、运维与安全文档
infra/            单机生产 Compose、Caddy、Prometheus/Grafana/Alertmanager、k6 压测与备份恢复脚本
mineru_service/   可选 MinerU 高精度 PDF 解析边车服务
scripts/          本地/CI 一键质量校验脚本（verify.ps1）
```

---

## 文档导航

| 文档 | 内容说明 |
|---|---|
| [docs/api.md](docs/api.md) | `/api/v1` 接口契约、权限边界与 SSE 事件协议 |
| [docs/configuration.md](docs/configuration.md) | 环境变量、运行时配置、Provider 与检索参数详解 |
| [docs/frontend.md](docs/frontend.md) | 前端信息架构、工作台交互与响应式设计说明 |
| [docs/it-service-agent.md](docs/it-service-agent.md) | 受控 IT 服务台 Agent 工具白名单与四眼审批机制 |
| [docs/data-evaluation-platform.md](docs/data-evaluation-platform.md) | 数据治理、知识快照、冻结评测集与后台评测中台 |
| [docs/demo-runbook.md](docs/demo-runbook.md) | 2 小时隔离访客 Demo 初始化与演练手册 |
| [docs/operations.md](docs/operations.md) | 部署、迁移、健康检查、备份恢复与故障排查 |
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

# 前端 lint、单元测试、类型检查与生产构建
cd frontend
npm run lint
npm run test:unit
npm run typecheck
npm run build
```

完整本地/CI 门禁脚本见 `scripts/verify.ps1` 与 `.github/workflows/quality.yml`。

---

## 已知边界与安全提示

- **默认关闭项**：`RERANK_PROVIDER=none`、`ENABLE_REGENERATE=false`、`ENABLE_AGENTIC=false`、`ENABLE_GRAPHRAG=false`、`MINERU_ENABLED=false`、`CLAMAV_ENABLED=false`（生产 Compose 开启）均为按需启用能力，接入外部服务前请先在隔离环境验证效果与成本。
- **生产安全**：暴露至公网前务必关闭 `DEBUG`、替换默认 `JWT_SECRET` 与管理员密码，并配置加密密钥与日预算限额，详见 [SECURITY.md](SECURITY.md)。

---

## License

Released under the [MIT License](LICENSE).
