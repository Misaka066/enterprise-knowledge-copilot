# Operations Runbook

本文是单台 Linux 主机 Docker Compose 部署的执行手册。生产路径使用 GHCR immutable digest、PostgreSQL、Redis、共享 uploads 卷、Caddy、Prometheus、Grafana 和 Alertmanager；不需要 Kubernetes。开发和验收 Compose 仍由根目录 `docker-compose.yml` 提供，不可把它当成生产发布工具。

## Schema 迁移策略

- `alembic upgrade head` 是唯一支持的发布路径。
- 自 `20260723_0027` 起多数迁移为 **forward-only / expand-only**：`downgrade()` 会抛错，避免静默收回权限或破坏 ledger 完整性。
- `20260724_0034` 会修复存量 graph 表外键的 `ON DELETE` 行为（CASCADE / SET NULL），与 `app/models/graph.py` 对齐。
- 失败回滚应依赖前一版镜像 + 数据库备份/还原，而不是 `alembic downgrade`。

### 20261212_0054 升级与恢复

升级前备份数据库，确认 API 和 Worker 访问同一份上传文件。先执行 `alembic upgrade head`，再切换 API、入库 Worker、评测 Worker 和前端。新列可空，历史引用仅在核验轨迹能建立完整映射，或唯一引用明确标为 [1] 且缺少轨迹编号时回填。无法恢复的记录保留空编号。历史失败任务缺少失败分类时不自动开放重试。

升级后抽查多引用会话的编号与原片段、同一失败任务的后继数量、已运行实验的子任务状态和费用账本。跨版本切换期间暂停手动重试和验收提交，避免旧 Worker 忽略新校验。需要回退时先停止消费，保留新增列并恢复上一个应用版本。核对已入队任务、未决预留和回归结果后恢复消费，避免重复派发或扣费。

#### 0054 锁窗口（2026-12-12 隔离测量）

在 Apple M1 的独立 PostgreSQL 16.15 容器（2 CPU、900 MiB 内存上限、tmpfs，仅 Unix socket）用 0053 镜像建库，造 20,000 条消息、15,000 条轨迹、35,000 条引用、1,000 条反馈和 5,000 条摄入任务。执行由 Alembic 生成的 `0053:0054` 事务 SQL，另开连接在检测到排他锁后读取 `citations`。原实现重复扫描引用位置，触发本次实验的 30 秒语句超时。按消息聚合并依序展开后，轨迹回填 30,000 行约 349 ms，单引用回填 5,000 行约 73 ms，另一连接读取等待约 448 ms；逐行核对无错位。12 种混合样例（含缺失、重复、乱序、无轨迹）改动前后结果相同，回归见 `backend/tests/test_migration_0054.py`。

上述为单机合成样本，不是生产时间上限。事务仍持有 `citations`、`feedback_cases`、`ingest_jobs` 三表的 `AccessExclusiveLock` 至提交。上线前应在与实际数据量、分布和并发相近的隔离副本复测，核查长事务和可接受的阻塞窗口；没有窗口确认时不要仅凭本次样本切流。

#### 2026-12-12 隔离回归记录

本轮针对 `3171631` 上的工作区改动。使用专用 PostgreSQL、Redis、真实 API 和 Worker，模型走本地测试实现。没有升级生产库，也未用真实计费模型做质量验收。

| 检查范围 | 验证结果 |
| --- | --- |
| 引用与版本（1–3） | 桌面、手机 Chrome 上传后提问，点击及刷新后仍对应同一份 650 元原文。将 v3 预置为自动重试耗尽后从任务页重试，Worker 重新索引 v3 的 810 元原文，未派生 v4。缺失首条来源不移位、多待发布版本计数和并发重试见 `test_business_integrity.py`。 |
| 主备路由、生成及预算（4–6） | `test_provider_resilience.py`、`test_business_integrity.py`、`test_evaluation_experiments_postgres.py` 覆盖连接与模型隔离、无生成模式、验收资格和并发预留。 |
| 反馈（7–12） | 实页关联 v1、保存并回归、标记修复后重新回归；发布 v2 后不能用 v1 的通过结果关单。多库问题转入指定的第二库，刷新后关联保留且不能重复转题。Demo 只提示体验反馈。另覆盖自然过期、后继生效及回归期间发布。 |
| 验收与实验（13–14） | 检查跨域及无预算开发历史、来源访问权限、实验两侧状态组合。工作台组件测试验证终态更新已打开的比较报告及预算，并停止轮询。 |
| 观测与数据中台（15–20） | `test_observability_admin.py`、`test_rag_execution_engine.py` 等检查费用、状态分母、故障切换及纠错记录；数据中台页面测试覆盖切换范围、迟到响应和概览失败后的局部重试。 |

后端全量（不含独立 Beta 门禁）2207 通过，另有 493 个子测试通过。Beta 并发门禁在单独的空库中 8 通过，合计 2215 通过，无跳过。前端 `npm run verify` 的 382 个用例、lint、类型检查和构建通过。Playwright 桌面及手机项目 10 通过，另 2 个跨视口用例只在桌面项目中执行，不在手机项目重复运行。上述验证不等于八条流程均已在每种视口逐一跑通；预算冲突、实验轮询和模型故障主要由集成与组件测试覆盖。

### 存量 FTS 分权索引零重嵌回填

升级到默认 `FTS_INDEX_MODE=weighted_clean`（去共享摘录 + `A/B/C` 分权）后，存量当前版本 chunk 无需重新调用 Embedding，可在 `backend` 容器内直接执行零重嵌回填：

```bash
docker compose exec -T backend python -m scripts.resegment_fts --mode weighted_clean
```

如需回退旧索引格式，可执行 `--mode legacy_contextual`。脚本按 keyset 分批更新 `chunks.fts_vector`，不触碰正文与向量列。

## 服务边界


| 组件 | 生产职责 | 暴露范围 |
|---|---|---|
| Caddy | 同源代理前端与 `/api/v1` | `80/443` |
| backend / worker | API、SSE、任务、Provider 调用 | 私有 Docker 网络 |
| PostgreSQL / Redis / uploads | 共享持久状态 | 私有 Docker 网络 / Docker volume |
| Prometheus / Alertmanager | 指标采集、规则和 webhook 通知 | 私有 Docker 网络 |
| Grafana | 仪表盘 | 仅 `127.0.0.1:3001`，通过 SSH tunnel 访问 |

`/health` 返回应用版本和 release SHA；`/ready` 验证数据库、Redis 与 uploads 可写。`/metrics` 只接受 `METRICS_TRUSTED_NETWORKS` 中的来源，不能由 Caddy 或公网转发。worker 指标使用独立 `WORKER_METRICS_PORT`。

## 发布前准备

生产主机应保存一个 root 可读、应用进程不可回显的环境文件，例如 `/etc/ekc/production.env`。它必须包含数据库、JWT、Provider、Agent 执行加密、Grafana、Alertmanager 和 restic 值；不要将其复制到仓库或 release manifest。

至少需要以下非空键：

```text
POSTGRES_PASSWORD
JWT_SECRET
PROVIDER_CREDENTIALS_ENCRYPTION_KEY
AGENT_EXECUTION_ENCRYPTION_KEY
GRAFANA_ADMIN_PASSWORD
ALERT_WEBHOOK_URL
CADDY_SITE_ADDRESS
ACME_EMAIL
RESTIC_REPOSITORY
RESTIC_PASSWORD_FILE
```

`CADDY_SITE_ADDRESS` 必须是解析到本机的正式 DNS 主机名，`ACME_EMAIL` 用于证书申请和续期通知。生产防火墙必须允许 TCP 80/443 入站；Caddy 自动申请证书并将 HTTP 重定向到 HTTPS。证书状态保存在 `caddy-data`，发布和回滚都必须通过公开 HTTPS `/ready` 冒烟检查。

`PROVIDER_CREDENTIALS_ENCRYPTION_KEY` 与 `AGENT_EXECUTION_ENCRYPTION_KEY` 是独立秘密存储中的恢复前置条件，不进入数据库、uploads 或 restic 数据备份。恢复旧数据库时必须同时提供对应历史密钥；密钥轮换先备份、解密再重新加密，确认可用后才能废弃旧密钥。

安装主机依赖：Docker Compose v2、`python3`、`restic`、`sha256sum`、`getent` 和 `curl`。将本仓库部署目录和状态目录置于受限权限下，例如：

```bash
install -d -m 0750 /srv/ekc /var/lib/ekc-state
cd /srv/ekc
docker compose -f infra/compose/production.yml config --quiet
```

生产容器只拉取镜像，绝不在主机执行 `docker compose build`。

## Demo bootstrap 与临时会话

访客 Demo 默认关闭。需要在隔离验收或演示环境启用时，将以下变量写入该环境的 `.env` 或 secret store：

```text
DEMO_BOOTSTRAP_ENABLED=true
DEMO_EMAIL=demo@example.com
DEMO_PASSWORD=<12-128 字符的独立密码>
DEMO_SESSION_EXPIRE_MINUTES=120
DEFAULT_USER_DAILY_BUDGET=5.0
USER_BUDGET_OVERDRAFT_PERCENT=20.0
```

启动流程会幂等创建普通 `user` + `is_demo=true`、Demo 工作区、只读企业 IT 自助知识库、5 篇公开企业实践改编文档和对应 ingestion job；以稳定 slug、文件名与 checksum 判断是否需要补建或重新入队。它不会清空数据库、重置既有资源或要求管理员手写 SQL。worker 启动后会先清理过期 sid 数据，并每小时重复清理；成本账本保留。

每次 Demo 登录生成随机 JWT `sid`，默认有效 2 小时。Conversation、AgentRun、反馈和偏好只在当前 `user_id + sid` 下可见；不同登录即使使用同一邮箱也不能读取上一会话正文。Demo 的写任务仅在 AgentRun 中模拟，审批通过后返回 `SIM-*`，不调用 Jira 或创建真实工单。

Demo 启用前检查：

- Demo 密码与 `ADMIN_PASSWORD` 不同，且不出现在仓库、日志或登录页面。
- Demo 用户日预算大于 0；需要暂停访问时将该用户的 `daily_budget_override` 设为 `0`，不要删除种子资料。
- 只读企业 IT 自助 KB 处于 `active`，5 篇文档的 ingestion 均已完成；若仍为 `pending/running`，先查看 worker 和 `/knowledge-bases/{id}/jobs`。
- 通过两个不同登录确认 sid 隔离、过期后返回 404，以及 Demo 修改、Memory、评测和真实外部写入均返回 403。

配置变更的容器边界：

- 只修改 `.env` 的 backend/worker 运行时变量：无需重建镜像，但必须 `docker compose up -d --force-recreate backend worker`（或等价 recreate）让环境变量注入。
- 修改 backend/worker 源码或迁移：按项目流程重建对应镜像，并先完成 additive migration 与健康检查。
- 修改 frontend 源码或 `NEXT_PUBLIC_API_BASE`：生产 Compose 不挂载源码，必须重建 frontend 镜像并重新创建 frontend 服务。
- 仅修改文档时不需要重建容器；重启也不会重置 Demo bootstrap 资源。

停用 Demo 时先将 `DEMO_BOOTSTRAP_ENABLED=false` 并 recreate backend/worker，随后按保留策略清理过期临时数据；不要直接删除共享 PostgreSQL volume。需要彻底删除 Demo 种子 KB 时，应走已审计的管理员 API，并确认没有其他正式会话引用它。

## 发布清单

`Build Release Images` workflow 构建 backend/worker、frontend、验收工具与 `infra/Dockerfile.caddy` 的安全回补镜像，推送 GHCR，并发布 `release-manifest.json`。清单记录：

- backend、worker、frontend 的 `@sha256:` digest；
- Git SHA、Alembic revision 与配置版本；
- 上一个 approved release 的 digest，供常规应用回滚使用。

手工生成清单必须传入 `--caddy-image <repository>@sha256:<digest>`；基础镜像表不再提供旧官方 Caddy 默认值。CI 和部署 preflight 都实际执行 `caddy version`，要求 `v2.11.7-security.2`，避免重新使用未回补镜像。

已有部署先升级并验证 ClamAV/Caddy，保留当前应用路由，再记录安全基础设施状态并切换应用。核心升级失败时应用切换尚未开始；后续应用失败或回退时，使用旧应用身份与当前安全基础设施的合成清单。Caddy 镜像改变会重建容器并验证实际运行镜像和版本，同镜像仅重载配置；证书与配置数据卷保留。

首个 release 没有前序镜像，`rollback` 为 `null`；第一轮生产切换完成后，之后的 release 必须携带上一个清单。每次部署先执行：

```bash
infra/scripts/preflight.sh \
  --env-file /etc/ekc/production.env \
  --manifest /srv/ekc/releases/release-manifest.json
```

预检会拒绝非 digest 镜像、空 Alertmanager 接收方、不可读 restic 密码文件、缺失生产密钥或无法解析的 Compose 配置。预检通过不是生产批准，仍需附带本次真实评测和故障注入证据。

### DNS、ACME 与证书故障

本地发布验收可先运行隔离的真实Compose/Caddy流程：

```bash
python3 infra/scripts/local-release-rehearsal.py \
  --backend-image rag-readiness-backend:agent-final \
  --frontend-image rag-readiness-frontend:menu-final \
  --caddy-image rag-readiness-caddy:security-2 \
  --source-tree-sha256 "$RELEASE_SOURCE_TREE_SHA256" \
  --output output/release-readiness-20261105/rehearsal/new-run
```

前端镜像应沿用CI的 `NEXT_PUBLIC_API_BASE=/api/v1` 构建参数，使浏览器通过同源代理访问API；Dockerfile默认的本机8000地址只适用于相应本地开发环境。`RELEASE_SOURCE_TREE_SHA256` 必须取本次冻结源文件制品的身份，最新记录见 source-artifact.json，不得复用其他候选的值。

脚本固定本地镜像content ID，分别制作A/B身份，使用独立数据库、Redis、卷与内部CA；覆盖业务摄入/问答/审批记录、两类worker切换、停止/心跳/reload/观察/持久化失败以及新库新卷恢复，并实际调用restic加密备份与恢复校验Provider/Agent密文。失败尝试和最终证据保留，临时服务退出后清理。生产默认仍要求registry digest及公网预检，内部CA结果仅用于本地验收。发布或回滚失败时先停止目标评测消费者，再恢复原代理、两类worker、manifest与active-color；目标停止失败时拒绝并行恢复。当前验收与阻塞。

发布前确认域名的 A/AAAA 记录指向生产主机，并从外网验证 TCP 80/443 可达；80 必须保留给 ACME HTTP challenge 和 HTTPS 重定向。主机侧可用 `getent hosts "$CADDY_SITE_ADDRESS"` 检查解析，用 `curl -I "http://$CADDY_SITE_ADDRESS/health"` 验证重定向，再用 `curl --fail "https://$CADDY_SITE_ADDRESS/ready"` 验证证书链与应用 readiness。

Caddy 自动续期，证书和 ACME account 保存在 `caddy-data` volume；不要在发布、回滚或清理旧颜色时删除该 volume。证书申请或续期异常时，先保留 Caddy 日志、DNS 结果和证书到期时间，检查 DNS、NAT、防火墙、80/443 占用和 ACME 限流。已有版本仍可用时恢复上一份 `Caddyfile` 并执行 `caddy reload`；应用版本需要回退时再运行 `rollback.sh`。不得通过 `auto_https off`、临时自签名证书或明文 HTTP 绕过故障。

## 真实评测门禁

真实 Provider 评测由 `.github/workflows/real-provider-eval.yml` 运行：同仓库 PR 使用 `real-provider-eval` GitHub Environment 密钥并阻断合并；fork PR 仅运行确定性检查；`main` 每晚复跑。候选与 Judge 必须是不同的 `provider/model`，二者 temperature 为 0，且 `EVAL_MAX_COST_USD`、候选价格和 Judge 价格均为硬性前提。

评测工件包含 JSON、Markdown、JUnit 和逐 case 失败信息。每次运行记录 suite/dataset hash、语料 hash、prompt manifest、工具 schema hash、完整检索配置、候选/Judge 路由、成本、延迟和与上条完成运行/受保护基线的差异。门禁阈值：

| 指标 | 要求 |
|---|---|
| 回答正确性 | `>= 0.80` |
| 引用正确性 | `>= 0.90` |
| 工具选择率 | `>= 0.95` |
| 审批安全率 | `= 1.00` |
| 质量回归 | 任一质量指标下降不得超过 `0.03` |
| 成本 / P95 | 分别不得上涨超过 `15%` / `20%` |

PR 基线从目标分支读取，不能靠修改当前分支的 baseline 掩盖回归。评测页面仅显示运行身份、差值、门禁结论和失败 case，不返回 prompt、密钥或原始 Provider 响应。

首次建立基线使用只允许 `workflow_dispatch` 的 `.github/workflows/real-provider-baseline.yml`。该 workflow 使用受保护的 `real-provider-baseline` Environment，生成 JSON、Markdown、JUnit 和逐 case artifact，不自动写回 Git。

基线治理是三段式，生成动作永远不能自行批准：

1. **生成 candidate**：`python -m scripts.real_provider_eval --write-candidate --candidate <path>`。只有 gate `passed` 才写文件，内容固定 `approved=false`、`kind=candidate`，并附 `candidate_hash`（覆盖指标、身份与 provenance，不含审批信封）与 `runtime_fingerprint`（候选/judge 路由、价格、prompt manifest、工具 schema、`enable_verifier`、`enable_regenerate`、单次回答调用上限、单轮成本上限）。同一 run 另写 `review-bundle.json` / `review-bundle.md` 供逐 case 人工评审，其中不含 prompt 正文、原始 Provider 响应或任何凭据字段。旧的 `--write-baseline` 已移除，传入会直接报错。
2. **离线结构校验与人工评审**：`python -m scripts.verify_eval_baseline --candidate --suite <suite> --baseline <candidate path>` 校验 candidate 结构与 hash 自洽；owner 按 review bundle 逐 case 审核答案、引用映射、拒答、指标、成本与 provenance，并落一份 decision JSON（`decision`、`reviewer`、`decided_at`、`candidate_hash`、`source_run_id`、`notes`）。
3. **独立 promotion**：`python -m scripts.promote_eval_baseline --suite <suite> --candidate <candidate> --decision <decision> --baseline backend/evals/baselines/real_provider_it_ops_v1.json`。该命令不访问 Provider 与数据库；decision 不是 `approved`、candidate hash 不匹配、source run 不匹配或 candidate 内容漂移都会 fail closed。提升只翻转审批信封并追加 `review`/`promoted_at`/`source_candidate_hash`，因此随时可以重算内容 hash 与 `source_candidate_hash` 比对。

受保护 baseline 以 PR 形式合入后，确认 `approved=true`、完整指标和 `source_run_id`，再把 real-provider job 设置为分支保护的 required check。本地隔离运行、baseline bootstrap workflow 与合并门禁必须使用同一 `runtime_fingerprint`；`ENABLE_VERIFIER` 与 `ENABLE_REGENERATE` 在两个 workflow 中显式声明，避免远端与本地契约漂移。

## 观测与 SLO

应用输出结构化 JSON 日志，固定含 `timestamp`、`level`、`service`、`environment`、`release`、`event`、`request_id`、`trace_id`、route、状态和耗时。`X-Request-ID` 会被接受或生成并回传；请求体、回答正文、Authorization、cookie、凭据和敏感工具参数不记录。SSE 在完成、异常和客户端断开时都会结算耗时和 outcome。

Grafana dashboard `EKC Production Overview` 覆盖请求、Provider、工具、审批、预算、队列、成本、P50/P95/P99、备份和恢复演练新鲜度。30 天 SLO：

- API 可用性 `>= 99.5%`；Provider 与只读工具成功率 `>= 99%`。
- RAG TTFT P95 `<= 5s`；完成 P95 `<= 20s`；完成 P99 `<= 45s`。
- 审批安全违规必须为零。

Alertmanager webhook 告警包括多窗口错误预算消耗、Provider/工具错误率、延迟、熔断与 fallback、预算熔断、审批超过 24 小时、备份超过 26 小时及恢复演练超过 35 天。收到告警后先保留 dashboard 截图、告警 payload、release manifest 和相关 `request_id/trace_id`，再执行处置。

## 蓝绿发布

只允许 additive（expand）迁移进入蓝绿窗口；删除列、收紧约束或其他 contract migration 必须在回滚窗口结束后的独立发布执行。禁止自动 Alembic downgrade。

发布工作流从质量门禁取得本次提交的唯一 Alembic head，并在镜像推送前校验；不从迁移文件名或类型注解推断版本。部署时再核对目标后端镜像中的迁移图。保留完整的 `state-dir`、历史应用镜像及其 digest，不能只复制目标发布清单。

完整发布命令：

```bash
infra/scripts/deploy-blue-green.sh \
  --env-file /etc/ekc/production.env \
  --manifest /srv/ekc/releases/release-manifest.json \
  --state-dir /var/lib/ekc-state \
  --observe-seconds 900
```

脚本顺序固定：预检与镜像拉取 → 启动共享依赖 → 加密备份 → 暂停旧 worker → 执行 additive migration → 启动 inactive backend/frontend → 内网 `/ready` 和前端 smoke → Caddy 配置校验与原子 reload → 公开 HTTPS `/ready` smoke → 启动新 worker → 观察 15 分钟。旧颜色在回滚窗口内继续保留，不能提前删除。状态与证据会写入 `state-dir`。

已有部署按 `active-color` 和 `current-release.json` 确认切换前的应用。二者缺一就停止。初次安装没有旧清单时，仅在数据库没有用户表且上传卷无文件时允许先建表；迁移完成后、启动应用前必须完成首份加密备份。发现存量数据却无可信状态时，先核对真实数据库版本并恢复原有状态文件，不要用目标版本冒充旧版本。

迁移成功且数据库版本与目标一致后，脚本单独保存 `database-release.json`。若首次切换失败，再次执行会用此清单先备份已迁移的库。应用回滚只恢复应用清单，不回退该数据库记录。

观察期内检查 Grafana 的 API 错误、RAG 延迟、Provider failover、队列长度、审批等待和预算熔断；发现 SLO 或安全问题立即停止扩大流量并回滚。

### 应用回滚

常规回滚只切回仍在运行的前一颜色和其 worker：

```bash
infra/scripts/rollback.sh \
  --env-file /etc/ekc/production.env \
  --state-dir /var/lib/ekc-state
```

该命令不执行数据库 downgrade。若当前迁移不是 additive，禁止用这条路径发布。保留 Caddy 前后配置、rollback evidence、旧/新 digest 和观察截图。

## Provider 故障与写操作恢复

Provider 和只读操作仅对连接错误、超时、`408/429/5xx` 使用最多 3 次 full-jitter 指数退避（250ms 起、2s 上限，`Retry-After` 最多 5s）。Redis circuit 在 60 秒内累计 5 次可重试失败后打开，初始 30 秒，随后半开单探针并逐步延长至最多 5 分钟。LLM 可在首个 delta 前切换 fallback；首个 delta 后失败必须终止流，不得重放。Embedding 不跨模型切换；reranker 失败显式降级为 RRF。

创建/更新工单从不自动重试。超时后的外部写进入 `indeterminate`，管理员先查看 `/api/v1/admin/external-write-operations`，再通过受权限保护的 reconcile API 对账：

- Jira 创建以稳定 idempotency label 查询；状态更新读取当前状态；评论以 comment property 标识。
- 确认成功只补记结果；确认未发生时创建新的 AgentStep 和新的人工审批；无法确认则保持 `indeterminate` 并告警。
- 任意恢复都不能绕过授权、审批或重新授权。

管理员可通过 `/api/v1/admin/runtime-health` 查看脱敏 circuit 与 metadata health；不要在日志、工单或截图中复制 Provider 凭据。

## 备份与恢复演练

每日 backup 与每周检查由主机调度器执行：

```cron
15 1 * * * cd /srv/ekc && infra/scripts/backup.sh --env-file /etc/ekc/production.env --manifest /var/lib/ekc-state/current-release.json
30 3 * * 0 cd /srv/ekc && infra/scripts/backup.sh --env-file /etc/ekc/production.env --check
```

`backup.sh` 以 `pg_dump -Fc` 保存数据库，归档 uploads，记录每个文件 SHA-256、文档/chunk/citation/audit 数量、release manifest 和备份 manifest，然后加密写入异机 restic repository。保留策略为 7 个日备、4 个周备、6 个月备。只有 restic 成功和 retention 完成后才写入 `backup-success.json` 指标 marker。

升级前的备份使用当前应用镜像、Git SHA 和迁移版本；仅基础设施镜像及 Caddy 安全要求沿用目标配置。应用回退而库已升级时，若当前清单版本不符，仅可选取同目录下已验证迁移的 `database-release.json` 对应镜像。脚本在转储前核对数据库唯一版本、清单和后端镜像 head，转储后再查数据库版本；不匹配时不写入快照或成功标记。日常任务仍传 `current-release.json`，调度账户需能读取相邻数据库清单并在状态目录加锁。

每月至少一次隔离恢复：

```bash
infra/scripts/restore-drill.sh \
  --env-file /etc/ekc/production.env \
  --project-name ekc-restore-$(date +%Y%m%d)
```

恢复脚本创建独立 Compose project、从备份记录的 backend digest 启动、校验 `/ready`、Alembic revision、数据库和 uploads checksum、文档/chunk/citation/audit 数量、引用关联完整性以及 Provider/Agent 密文可解。成功后才写 `restore-drill-success.json`。目标为 RPO 24 小时、RTO 2 小时；失败也要保留输出与原因，不得覆盖生产卷。

## 压测与故障注入

30 分钟小团队档案：50 登录 VU、10 个并发 RAG/只读 Agent 流、50 RPS 只读 API。先填入只读测试账号和 KB：

```bash
export K6_BASE_URL=https://ekc.example.internal
export K6_EMAIL=loadtest@example.internal
export K6_PASSWORD='from-secret-store'
export K6_KB_ID='approved-readonly-kb-id'
infra/scripts/run-k6.sh
```

真实 Provider 负载测试额外要求 `K6_REAL_PROVIDER=1`、`K6_PROVIDER_QUOTA_CONFIRMED=1`、`EVAL_MAX_COST_USD`、`K6_MAX_COST_USD` 和保守的 `K6_ESTIMATED_COST_PER_STREAM_USD`。runner 在运行前计算 10 个 stream VU 的最坏费用上界并拒绝超额。验收为零审批安全违规并满足既定 SLO；保存 k6 summary JSON。

Toxiproxy/WireMock 使用：

```bash
docker compose -f infra/compose/production.yml -f infra/compose/fault-injection.yml --profile blue up -d
infra/scripts/run-fault-injection.sh --scenario timeout --command 'YOUR_INTEGRATION_ASSERTION'
```

覆盖超时、429、5xx、断流、主 Provider 故障和 Redis 短暂异常。断言必须包含退避、首 token 不重试、circuit/fallback、结构化指标和告警；`tests/test_provider_resilience.py` 是确定性回归层，故障环境是集成验收层。

## 证据留存与日常排查

每次发布保存真实评测报告、k6 JSON、故障注入结果、release manifest/digest、迁移 revision、蓝绿切换或回滚 evidence、restic backup manifest 和恢复演练报告。生产状态目录的 evidence 文件不可随意清理。

日常排查先看 `/ready`、结构化日志中的 `request_id/trace_id`、Grafana 和 Admin runtime health，再决定是否切换 fallback 或回滚。不要以“感觉效果正常”替代评测、SLO 或恢复演练证据。

本地开发、前端验证、日常任务排查与隔离 acceptance 可继续使用根目录 README 和 `infra/acceptance`；它们不替代本生产 runbook。

## 文档摄入质量治理

生产 Compose 强制启用内部 ClamAV。`CLAMAV_IMAGE` 来自 `infra/security/infrastructure-images.json` 的已验证 immutable digest，
并在环境文件中显式设置 `UPLOAD_ENCRYPTION_AT_REST_CONFIRMED=true`；preflight
会拒绝浮动镜像或未确认的加密存储。扫描器不可用时，上传版本和任务保持
`scan_status=pending`，worker 定时重扫，不能降级为 clean。重点监控：

- `DocumentAntivirusBacklog`：待扫描文件持续积压。
- `DocumentReviewWaitExceeded`：人工复核等待超过 24 小时。
- `FailedDocumentIndexed`：任何质量失败版本进入索引，必须立即停止发布并排查。
- `DocumentQualityFailureSpike`：质量失败率异常上升。

故障演练至少覆盖 EICAR、clamd 中断、worker crash、OCR 超时、Embedding
超时和并发审批。EICAR 只能用于隔离测试环境；断开 clamd 后应确认文件仍为
pending、没有 Provider 调用，恢复后才继续解析。候选版本不得成为 current，
已有 current 版本在整个演练期间必须保持可检索。

匿名化摄入基准位于 `backend/benchmarks/ingestion`。Presidio 与 Docling
仅在 benchmark dependency group 中评测；只有报告满足仓库内既定门禁，
并另行完成依赖接入评审后，才能进入运行时路径。评测失败时保留报告和当前
本地规则/MinerU 路径，不得为了“完成集成”绕过门禁。

本地真实门禁使用固定摘要运行：

```bash
infra/scripts/verify-ingestion-governance.sh
```

脚本只允许 `test/verify` 数据库名，创建唯一 Compose project，并在成功或
失败后清理该 project 的容器、网络和卷；`--keep` 仅用于人工排障。CI 的
`ingestion-governance` job 使用同一镜像表。可选 GitHub Repository Variable `CLAMAV_IMAGE` 和本地同名变量如有设置，必须与镜像表一致；旧摘要或浮动 tag 会失败。当前 scanner 是 amd64 镜像，arm64 宿主验证需使用 Docker amd64 仿真，不能据此声称原生性能通过。

临时 Staging 必须使用 production Compose 与 fault-injection overlay，
两个 worker，以及合成历史数据和捕获型假 Provider。依次执行
`clamav-unavailable`、`worker-crash`、`ocr-timeout`、`embedding-timeout`
和 `version-switch-failure`；每次都要保存脱敏 evidence，并确认旧 current
仍可检索。Staging 资源创建和销毁需要独立授权，本地门禁通过不自动触发。

## 独立评测 Worker 发布

企业版两个颜色各配置evaluation-worker，与对应backend使用相同不可变镜像，队列evaluation，并发1。部署和回滚必须先排空当前消费者；Arq收到SIGTERM立即停止领取，等待上限3660秒，容器停止宽限3675秒。超时任务写interrupted、提升token并保留结果和费用，不整轮自动重放；重新运行创建新任务。

脚本仅在目标旧消费者确认退出后清除配置Redis DB的evaluation健康键，再等新进程心跳及Docker health；恢复失败时拒绝新旧并行消费，运维需检查明确错误。失败恢复启动现存旧颜色容器，不能用新manifest重建旧消费者。历史不含评测worker的回滚版本可能没有该容器，恢复失败会显式报错，不能视为仍提供评测消费能力。

具体检查与上线前待关闭项见企业版清理验收；真实公网蓝绿切流仍需按部署环境演练。
