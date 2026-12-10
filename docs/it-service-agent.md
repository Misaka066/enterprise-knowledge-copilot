# IT 服务台 Agent

该功能把知识库问答之外的业务动作收敛为可审计的受控任务，而不是让模型直接访问 HTTP、SQL 或 Shell。

## 执行边界

1. Planner 的 JSON 只能产生四个白名单工具，且每次最多四步。
2. 每个工具参数由 Pydantic 校验；未知工具、超限参数或不可解析的模型输出都会回退为只读知识检索。
3. `create_ticket` 与 `update_ticket` 只创建审批记录，绝不会在初始请求中执行写操作。
4. 用户审批后使用稳定 idempotency key 调用 Adapter；已批准或失败的审批不能重复执行。失败需要重新发起 Agent Run，而不是重放旧请求。
5. 每个 Run、步骤、审批请求、策略拒绝、工具失败和写入完成都会落库并生成审计日志。
6. 对外 API、SSE 和审计中的工具参数与结果均为脱敏快照。待审批写工具的原始执行载荷以环境密钥加密后存入数据库，支持多 worker/副本读取；成功、拒绝或失败后立即清除密文，绝不会用 `***` 或未知参数写入外部系统。含 Bearer token、password 或类似凭据的写入参数会在审批前被拒绝。KMS 托管与密钥轮换仍列为 P1 交付项。

## Adapter

- `local`：默认 Adapter，写入 `service_tickets`，适合本地演示和自动化测试。
- `jira`：按 `JIRA_*` 环境变量调用 Jira REST；未配置完整地址、token 与项目 key 时拒绝执行。未通过真实 Jira 验收前，不应宣称已完成生产集成。

## 演示流程

访客 Demo 与正式管理员演示必须区分：

1. Demo 在统一会话输入“帮我创建 VPN 无法连接的工单”；模型自动路由进入任务处理，范围固定为只读企业 IT 自助 KB。
2. Demo 的 `create_ticket` 显示为 `awaiting_approval`。访客只能看到“已提交平台管理员审批”，受指派的 active、非 Demo 平台管理员在待审批队列中以脱敏摘要批准或拒绝；批准前后都不会调用本地/Jira Adapter。
3. 正式管理员或有写权限的用户可在具备写权限的 KB 中执行同一流程；批准后才允许调用已配置 Adapter，仍使用稳定 idempotency key。
4. 再次提交同一审批不会重复执行；正式任务可通过 `/agent-runs/{run_id}` 和 `/audit-logs` 查看完整链路。Demo Run 的正文仍必须匹配当前 `user_id + sid`，管理员只能通过精确审批接口处理脱敏项目，不能读取访客会话正文。

## 尚未验收的生产能力

OIDC/SCIM、工作区强制隔离、恶意文件扫描、集中化 OpenTelemetry/Prometheus、备份恢复演练、生产部署，以及真实 Jira/模型 Provider 验收仍需在拥有对应身份、基础设施和测试数据后执行。Demo 级隔离 Compose 工程闭环的边界见 验收报告。
