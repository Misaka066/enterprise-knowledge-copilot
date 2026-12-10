# 架构治理规则

本项目采用渐进式治理，不以一次性重写替代可回滚的小切片。新功能必须遵守以下边界。

## 治理基线（2026-07-15）

基线从治理前的 `HEAD` 读取，后续 PR 只比较同一口径：

| 指标 | 基线 | 当前目标/结果 |
| --- | ---: | ---: |
| 后端测试 | 全量测试套件 | 统一由 `scripts/verify.ps1` 执行 |
| `settings/page.tsx` 行数 | 821 | 路由入口 ≤ 250（当前已拆为 108） |
| 设置页页面级 `useState` | 6 | ≤ 5（当前 4） |
| `client.ts` 顶层导出 | 114 | 0；facade 已删除，ESLint 禁止恢复宽泛导入 |
| `chat.py` 直接 `commit/rollback` | 7 | 0 |
| `agent_runs.py` 直接 `commit/rollback` | 8 | 0 |

指标用于发现治理回退，不作为单独的质量评分；行为、错误语义和测试覆盖优先。

## 模块与职责

- 页面只负责组合 UI、用户输入和页面级路由状态；跨页面请求编排放在 feature hook 或 query 中。
- API 路由只负责鉴权、参数解析和响应转换；Chat/Agent 工作流的状态机、错误恢复和事务提交由单一 coordinator 拥有。
- Provider、检索和 RAG 保持小 interface；新增 seam 只有在生产 adapter 与测试 adapter 都存在时才引入。
- 不新增泛型 Repository 层。数据库 session 作为显式依赖传入拥有工作流的模块。
- 公开 interface 的行为测试优先于私有函数测试；纯算法模块才直接测试内部函数。

## 复杂度护栏

以下是需要拆分或记录例外的信号，而不是机械的质量分数：

- workflow 函数超过 120 行或分支超过 30 个。
- 页面超过 350 行，或页面级 `useState` 超过 12 个。
- 一个路由同时编排多个领域、拥有 provider I/O 和数据库提交。
- 一个模块的 interface 需要调用者了解多个独立领域的状态与错误语义。

长实现不必然是问题：如果模块有小的公开 interface、依赖可注入、测试穿过该 interface，则优先保留其外部 seam，只阶段化内部实现。

## 事务与流式工作流

- Provider I/O 不放在数据库事务中。
- 深层只读阶段使用独立 `AsyncSession`；关闭 reader 不提交、回滚或 expire coordinator 持有的 unit of work。
- Chat/Agent 的 durable checkpoint 必须由 coordinator 明确提交。
- 路由不得直接调用 Chat/Agent 工作流的 `commit()` 或 `rollback()`。
- 已提交的回答、审批和状态不能因后置记忆、审计或清理失败而回滚。
- 公开 API、SSE 事件和数据库 schema 变更需要单独的迁移计划；治理切片默认不改变它们。

## 每个切片的验收

每个治理切片必须通过 `pwsh ./scripts/verify.ps1` 和 `git diff --check`；需要验证生产镜像时使用 `-WithImages`。新增前端行为同时补 Vitest/Testing Library 交互测试和至少一条关键浏览器冒烟路径。
