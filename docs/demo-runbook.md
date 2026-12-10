# Demo Runbook

本文覆盖两条演示路径：访客使用普通 Demo 账号体验统一助手，管理员使用正式权限展示知识库维护和治理能力。访客路径不需要手工写数据库，也不提供自动登录或一键绕过认证。

## 演示目标

访客 Demo 应在 2–3 分钟内完成：

1. 从 `/login` 登录并直接进入统一工作台。
2. 询问 VPN 问题并查看行内引用与来源详情。
3. 输入创建 VPN 工单的自然语言请求，由模型自动路由为任务。
4. 等待平台管理员复核模拟写操作。
5. 管理员批准后刷新 Conversation，确认获得 `SIM-*` 工单号。
6. 确认 Conversation 历史、移动端导航和刷新后的任务状态可恢复。

管理员完整路径额外覆盖知识库创建、文档上传、处理记录、成员、图谱、检索调试、评测、工作区和系统设置。

## 启用访客 Demo

复制配置模板后，在 `.env` 设置：

```text
DEMO_BOOTSTRAP_ENABLED=true
DEMO_EMAIL=demo@example.com
DEMO_PASSWORD=<满足 12–128 字符策略的独立密码>
DEMO_SESSION_EXPIRE_MINUTES=120
DEFAULT_USER_DAILY_BUDGET=5.0
USER_BUDGET_OVERDRAFT_PERCENT=20.0
```

`DEMO_BOOTSTRAP_ENABLED` 默认关闭。不要把部署密码写回 `.env.example`、README、登录页或截图。

使用生产镜像式本地 Compose：

```bash
docker compose up -d --build
docker compose ps
```

backend 和 worker 启动时会幂等执行 bootstrap：

- 创建或复用 `is_demo=true` 的普通 `user`，不新增 Demo RBAC role。
- 创建或迁移为 `企业 IT 演示工作区`，并保持 viewer membership。
- 创建 slug 为 `demo-vpn` 的只读 `企业 IT 自助知识库`；该 slug 是兼容既有安装的稳定内部标识。
- 创建 5 篇静态 Markdown 文档，按文件名和内容 checksum 判断是否需要重新摄入；旧 `vpn-quick-guide.md` 会在同一文档下升级为新的 VPN 指南版本。
- 语料改编自采用 CC BY-SA 4.0 的 GitLab Handbook，来源和改编范围记录在 `backend/app/demo_corpus/ATTRIBUTION.md`。
- 使用本地 `dev` generation/embedding Provider，避免访客路径依赖真实凭据或价格配置。
- 失败的种子摄入可安全重新入队；容器重启不会清库或重复创建资源。
- backend 与 worker 使用数据库 advisory lock 串行化整个 bootstrap；首次并发启动不会因唯一约束竞争而失败。

因此启用 Demo 只需要配置环境变量并重启相关服务，不需要执行 SQL、手工插入用户或反复初始化数据库。

只修改 `.env` 时不必重建镜像，但必须 recreate backend/worker 使新环境变量生效：

```bash
docker compose up -d --force-recreate backend worker
```

修改 frontend 源码或 `NEXT_PUBLIC_API_BASE` 后才需要重建 frontend：

```bash
docker compose up -d --build frontend
```

## 访客演示流程

1. 打开 `http://localhost:3000/login`，使用 `.env` 中的 `DEMO_EMAIL` / `DEMO_PASSWORD` 登录。
2. 确认登录后直接进入工作台，左侧显示当前工作区、知识库入口和 Conversation 历史，不出现营销中转页或“问知识/办任务”双入口。
3. 点击或输入“VPN 是什么，能做什么？”。确认回答说明加密流量和授权访问用途，而不是返回客户端安装条件；正文出现行内引用和来源入口。
4. 点击引用。确认 Inspector 显示 `vpn-quick-guide.md`、`企业 IT 自助知识库`、章节和原文片段。
5. 输入“帮我创建一个 VPN 故障工单”。确认模型自动路由为 task Message，状态为等待审批，界面明确显示“模拟”。
6. 在任务 Inspector 确认提示“已提交平台管理员审批，请等待处理”，且没有批准或拒绝按钮。
7. 由非 Demo 平台管理员完成下方的复核步骤后，刷新页面或从 Conversation 历史重新打开会话。确认结果为 `SIM-{Run ID 前 8 位}`，状态为“模拟已完成”，而不是回退为“正在制定计划”。
8. 打开个人设置，确认只展示个人偏好和 Demo 剩余时间，不展示 Provider、模型 ID、token limit 或预算策略。

建议同时演示另外三个 starter prompt：

```text
如何申请新的系统访问权限？
公司设备丢失后应该怎么处理？
帮我创建一个 VPN 故障工单
```

## Demo 安全边界

- 每次 Demo 登录生成随机 JWT `sid`，有效期默认 2 小时。
- Conversation、AgentRun 和个人偏好同时绑定 `user_id + sid`；其他 sid、过期 token 和没有 sid 的平台管理员读取时返回 404。
- Demo 可使用助手、只读企业 IT 自助 KB、引用、临时反馈、会话偏好和模拟 Agent。
- Demo 禁止工作区创建、上传、KB 修改、成员权限、评测、Memory 和真实外部写入。
- 服务端会把 Demo 访问强制限制到 canonical 的 `企业 IT 演示工作区` 与稳定 slug `demo-vpn`；即使数据库残留额外 membership/permission，也不会扩大可读范围。bootstrap 只自动清理不会破坏 owner 不变量的残留，历史 owner 关系必须先走显式转移流程。
- 创建/更新工单仍需审批。Demo 访客不能自审，系统会把模拟任务指派给 active、非 Demo 的平台管理员；没有可用管理员时任务 fail closed，不创建无归属的 pending 审批。
- 管理员审批队列只展示 Demo 模拟操作、工具、状态和过期时间等必要字段，不展示访客问题、Conversation 正文或 sid；审批后只写 AgentRun/Step 并生成 `SIM-*`，不创建 `ServiceTicket`、`ExternalWriteOperation`，也不调用 Jira。
- 服务启动时先清理过期临时数据；worker 每小时再次清理。Conversation 级联删除 Message、Citation 和 Feedback，成本账本保留。

单用户预算按北京时间自然日结算。达到 80% 时 Composer 显示 warning；达到 100% 时保留历史和草稿，只禁用新发送。已启动异步任务最多使用配置的透支比例，透支会冲减次日额度。

## 管理员完整功能演示

使用非 Demo 管理员账号登录后：

1. 在 `/kb` 新建知识库，上传 `.md`、`.pdf` 或其他允许格式。
2. 在文档页查看版本、解析状态、chunk 数和详情 Inspector。
3. 在处理记录页确认 ingest/reindex/reparse 状态和失败摘要。
4. 在成员页维护权限；最后一个 owner 保护必须生效。
5. 从知识库工具进入 `/debug` 和 `/eval`，验证候选分数、数据集与运行记录。
6. 在 `/workspaces` 维护工作区和成员，在 `/settings` 调整个人偏好。
7. 平台管理员在 `/admin/settings` 管理 Provider、检索策略、AI policy 和预算，在 `/admin/users` 管理用户与预算 override。
8. 打开工作台的“待审批任务”。对 Demo 模拟任务确认只有脱敏摘要，直接批准或拒绝；随后由 Demo 访客刷新原 Conversation 查看 `SIM-*` 或拒绝状态。

GraphRAG 默认关闭。需要演示时由有权限用户启用并在知识库图谱页触发构建；当前页面只展示真实实体/关系统计与构建历史，不伪造网络图。

## 响应式验收

演示录制或交付前至少检查：

- `1440×900`：280px 全局侧栏、820px 消息列、380px Inspector 和 Composer 均无双层滚动失控。
- `1024×768`：桌面断点下侧栏、消息和任务状态不重叠。
- `390×844`：移动顶部栏、全屏导航 drawer、全屏 Citation/Task 详情和 Composer 正常。
- `320×844`：会话标题、任务摘要、状态徽标、长文件名和输入文字可换行，不出现截断或横向溢出。

交互还应检查 `Escape`、Tab 顺序、焦点恢复、背景滚动锁、`Enter` 发送、`Shift+Enter` 换行和中文输入法组合期间不误发送。

## API 与运行状态冒烟

```bash
curl --fail http://localhost:8000/health
curl --fail http://localhost:8000/ready
docker compose ps
```

接口级验收至少确认：

- `/auth/me` 返回 `is_demo=true` 和 `demo_session_expires_at`。
- `/auth/me/budget` 返回额度、已用、预留、比例、状态和 `reset_at`。
- `/workspaces/{id}/assistant/turns` 可产生 answer、clarification 和 task 路径。
- Demo 模拟审批前为 `awaiting_approval`，仅受指派平台管理员可在待审批队列中处理；批准后为 `completed` 且返回 `SIM-*`。
- 模拟操作前后 `service_tickets` 和真实外部写入记录数量不增加。

## 验收记录

不要在 Runbook 复制某次测试数量或运行状态。最近一次完整执行的环境、revision、结果、证据和未验收项统一记录在 验收报告。
