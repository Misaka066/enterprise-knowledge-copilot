# 前端工作台说明

本文记录 Enterprise Knowledge Copilot 当前前端的信息架构、统一助手、响应式布局、Demo 限制和验证边界。产品定位以 PRODUCT.md 为准：这是高信息效率的企业工作台，不是营销落地页或传统卡片式后台。

## 技术基线

- Next.js 16.4.5 App Router、React 19.3.1、Node22.23.1、TypeScript strict；生产继续使用Webpack与standalone。迁移及实际验收见发布报告。
- Tailwind CSS 3.4；视觉 token 位于 `frontend/tailwind.config.ts` 和 `frontend/src/app/globals.css`。
- 服务端状态使用 TanStack Query；未保存表单使用 feature 内 draft state。
- API 按 domain 从 `frontend/src/lib/api/domains/` 导入，共享类型位于 `frontend/src/lib/api/types.ts`，传输和错误语义集中在 `frontend/src/lib/api/transport.ts`。
- 不增加第三方 UI、字体或图标依赖；图标统一从 `frontend/src/components/ui/icon.tsx` 的 registry 使用。

## 应用壳与导航

全局壳层由以下文件组成：

- `frontend/src/components/app-shell.tsx`：认证后页面框架、侧栏折叠状态和登录页简化壳。
- `frontend/src/components/app-header.tsx`：280px 桌面侧栏、56px 折叠侧栏、Workspace 切换、Conversation 历史、账户菜单和移动全屏导航 drawer。
- `frontend/src/app/layout.tsx`：字体、全局样式、Query/Overlay/Session provider。

响应式规则：

| 视口 | 导航结构 | 内容行为 |
|---|---|---|
| `>= 1024px` | 左侧固定 280px 全局侧栏，可折叠为 56px | 普通页面最大宽度 1280px；工作台消息列约 820px |
| `< 1024px` | 56px 顶部栏，菜单打开全屏 drawer | 不使用底部导航；Conversation、账号和 Workspace 都在 drawer 中 |
| `/login` | 简化品牌栏 | 360–400px 登录表单，无营销内容或 Demo 凭据 |

侧栏固定包含品牌、Workspace、创建会话、工作台、知识库、Conversation 历史、个人记忆、工作区、个人设置和账户菜单。平台管理员额外看到系统设置与用户管理；Demo 用户不显示无权入口，后端仍独立拒绝伪造请求。侧栏折叠状态保存在 `localStorage`，不写入个人偏好 API。

## 页面职责

| 页面 | 路由 | 当前布局与职责 |
|---|---|---|
| 统一工作台 | `/` | Conversation 消息流、模型自动路由、Composer、引用、task Message 和统一 Inspector |
| 登录 | `/login` | 邮箱/密码登录、显示密码、行内错误；登录后直接回工作台 |
| 知识库 | `/kb` | 搜索/状态工具栏、单层数据列表、创建 dialog；Demo 只读 |
| 知识库 Shell | `/kb/[id]` | breadcrumb、状态、文档数、权限、文档/处理记录/成员/图谱页签和工具菜单 |
| 文档 | `/kb/[id]/documents` | 上传 dialog、文件/版本/解析状态列表、分页校对预览、就地修正、验收发布与试问、重新解析对话框 |
| 处理记录 | `/kb/[id]/jobs` | 类型/状态筛选、自动刷新、运行进度与失败详情 |
| 成员 | `/kb/[id]/permissions` | 成员表格、权限调整、移除和唯一 owner 保护 |
| 图谱 | `/kb/[id]/graph` | 真实实体/关系统计与构建历史，不绘制无数据支持的网络图 |
| 个人记忆 | `/memories` | 私有/工作区来源列表和删除/拒绝/清空；Demo 显示只读空状态 |
| 工作区 | `/workspaces` | 可访问 Workspace、基本信息、通过 `SectionTabs` 切换的成员维护与“反馈受理”队列（受理人可分类指派、流转、回归、回告；知识库 owner 只读；普通成员不显示该区块）；Demo 只显示种子概况 |
| 个人设置 | `/settings` | 个人偏好（原生 `Switch` 开关与 `HelpTip` 说明）和 Demo 剩余时间，不返回模型或预算策略 |
| 系统设置 | `/admin/settings` | 平台管理员的模型与连接、检索策略、AI 策略、预算与用量（统一白卡 `Disclosure` 分组、`Switch`/`Checkbox` 原语与无重复解释的 `HelpTip`） |
| 用户管理 | `/admin/users` | 搜索/筛选、用户表格、创建 dialog、角色/状态/密码/预算 override |
| 评测 | `/eval` | 页头统一知识库选择器、`SectionTabs`（即时评测与历史 / 版本化评测流水线）、分段子页签、运行控制栏和详情 drawer；工作区体验摘要按 O-03 口径展示（核验通过率、用户评价有帮助、反馈覆盖率、问题解决情况、任务执行成功率、业务结果），每个比率标出分子/分母与统计范围，空分母显示“无数据”而不是 0% |
| 检索调试 | `/debug` | 查询工具栏、候选列表和选中 chunk 详情 split view |
| 兼容入口 | `/agent`、`/kb/[id]/chat` | 只转发 `kb`、`q`、Conversation 参数；不再传递 `mode=ask/task` |

## 知识生产：校对、修正与发布

文档页（`frontend/src/app/kb/[id]/documents/page.tsx`）把知识生产拆成四个 owner 可控的步骤，组件位于 `frontend/src/features/documents/`：

- **发布策略**：工具栏右侧显示知识库的 `publish_policy`；owner 可在“自动发布 / 验收后发布”之间切换（`PATCH /knowledge-bases/{id}`），非 owner 只读。“N 个待复核/待验收”计数来自复核队列，包含质量复核与验收发布两类版本。
- **分页校对预览**（`preview-panel.tsx`）：按 `seq` 分页展示版本全部片段（默认 50/页，`上一页 / 下一页`），显示版本状态、分段参数、修正应用数与每片段的完整内容（超过 500 字先显示摘录，可“展开全文”）、页码、字符区间和 `已修正` 标记；从引用跳转（`?document=&chunk=`）会打开包含该片段的页并高亮。
- **就地修正**：owner 点击“修正此片段”编辑文本，保存后标记“待提交修正”；“提交修正并生成新版本”要求填写修正依据，成功后该预览停止继续编辑并提示新版本号，避免基于过期版本再次分叉。非 owner 看不到修正入口。
- **版本记录**（`versions-panel.tsx`）：在抽屉内采用纵向列表布局（替代易挤压的宽表格），展示完整中文状态（索引/质量/脱敏/发布状态，覆盖 `unassessed`、`degraded`、`review_required` 等全部后端枚举）与分段/修正摘要；待验收版本对 owner 提供“试问 / 发布 / 退回”。发布与退回都要求填写说明（`TextInputDialog`）；已发布后提示用户可检索到新内容，被更新版本替代时提示未发布。
- **试问**（`trial-retrieval-panel.tsx`）：在版本记录内输入样例问题，对待验收版本运行检索，结果区分“候选版本 vN”与“已发布内容”，并统计候选命中数；没有命中时提示先检查分段或修正。发布或退回后面板自动关闭。
- **重新解析**（`reparse-dialog.tsx`）：替代原来的“重新解析（平衡）”快捷项，可选解析配置并填写文档级分段参数（片段长度 64–4000、重叠 0–500 且不超过片段长度一半，留空沿用文档最新版本的设置或全局默认）；前端先校验再请求，后端仍会复核。重建索引与重新解析均为 owner 操作。
- **清洗规则与预览**（`reparse-dialog.tsx` 的“清洗规则”区）：owner 可关闭“移除跨页重复的页眉/页脚”，或点击“预览清洗影响”（`POST /documents/{id}/cleaning-preview`，不落库、不产生模型费用，服务端解析“重新解析”将处理的同一份文件、沿用同一份现规则，并按对话框选中的原生解析配置解析）查看现规则与新规则各移除多少块、正文是否变化，并逐块勾选“保留”；预览列出命中页边规则的全部块（含已保留的，标注“现已保留/现已移除”），因此保留也可以在这里撤销；预览返回文档真正保留的哈希列表，勾选后随重新解析提交 `keep_hashes`。对话框只发送被改动的字段（开关或保留列表），未改动的规则由服务端沿用，避免切换开关时清掉已保留的块；预览使用的引擎或配置与该版本不同（MinerU 或 `auto` 版本）时会标注“仅供参考”。
- **结构检查与清洗摘要**（`preview-panel.tsx`）：预览顶部显示“清洗：移除了 N 个跨页重复的页眉/页脚块（第 x 页）、owner 指定保留 M 块”或“已关闭跨页页眉页脚移除”；有结构检查发现时展开“结构检查发现 N 处需要核对”列表（表格行列数不一致、条目编号跳号、括号未闭合、句子被截断、标题层级跳跃、整页无文字等），每条带页码、标题路径与说明，“定位片段 #seq”会翻到包含该位置的页并高亮片段；按页定位的发现（整页无文字）没有定位按钮。这些是需要核对的位置提示，不是最终结论。
- **适用期与替代关系**（`applicability-dialog.tsx`，I-07）：owner 的“更多操作 → 适用期…”设置生效/失效日期（北京时间整天、首尾都算）、替代的旧文档与说明，只提交改动字段（`applicabilityChanges`），日期倒置时前端先拦截；保存后重新加载列表，因为被替代的文档状态也会变。文档列表在元信息里显示“尚未生效 / 现行有效 / 已失效 / 已被替代”及适用期，不在期内的状态用琥珀色；`applicability.possible_conflicts` 非空时提示“可能与《…》是同一事项的不同版本，目前都会用于回答”（owner 另提示去设置替代关系）。回答下方在同一回答引用了互相标记的文档时（`conflictingCitationFiles`）说明“文件名相近、可能是同一事项的不同版本且没有设置替代关系”。评测页可选“适用期判断日”，运行记录与详情显示该次运行按哪一天判断适用期。
- **同章节邻段**：平台设置“同章节邻段补充数量”（`neighbor_expansion_chunks`，0 关闭）打开后，检索调试页（`/debug`）的候选列表会把补充进来的相邻片段标注为“同章节邻段（非检索命中）”。

## 统一助手

### Conversation 与消息

- `Conversation` 是唯一历史实体；侧栏不单独列 AgentRun。
- Message 使用 `message_kind=chat|task`。assistant task Message 通过 `agent_run_id` 关联真实 Run，刷新历史会话时前端会恢复 Run 状态和最近步骤。
- 用户消息使用浅灰气泡；assistant 回答使用无边框正文。引用为行内 `[n]`，回答末尾只保留“查看 N 个来源”。
- task Message 显示任务摘要、状态和最近步骤；点击后打开 Agent Inspector。
- 首个持久化 turn 后资料范围锁定，避免续聊时悄悄改变检索边界。

### Composer

- textarea 自动增高，支持 `Enter` 发送、`Shift+Enter` 换行，并忽略输入法组合中的 Enter。
- 发送中保留草稿，服务器确认接收后才清空。
- 左侧工具菜单承载知识范围和本轮处理方式；普通用户不显示模型、Provider 或 token limit。
- 默认 `handling=auto`。开启“始终显示处理方式”偏好后显示中文分段控件 `自动 / 仅查资料 / 执行任务`；非自动模式只影响下一轮并自动复位。
- 空会话统一提供 4 个高质量示例问题卡片（标准宽度 2×2，低于 480px 时单列）：企业 IT / Demo 工作区展示 VPN 问答、权限申请、设备丢失 SOP 与工单创建闭环；切换至 GitLab Handbook 工作区时自动切换为对应的 4 个高命中率中文跨语种示例问题。正式工作区同时在标题下方保留紧凑的知识库范围切换标签。
- 预算达到 80% 时在 Composer 上方提示；达到 100% 时保留历史和草稿，只禁用发送并显示北京时间重置时间。

### 自动路由与澄清

- `handling=answer|task` 直接覆盖，不调用分类模型。
- `handling=auto` 使用当前工作区 generation model，只读取当前输入和有限工具目录。
- 高置信 `route_decided` 只更新客户端状态，不在普通 UI 展示置信标签。
- 低置信输入在消息流显示服务端高频选项；点击后以原输入和本轮 handling 重提，不要求重新输入，也不会在澄清前创建 Conversation。
- 路由只选择回答或任务链路，不授予权限。写步骤仍需 KB 权限复核和 Inspector 审批。
- 澄清按 `clarification_required.kind` 呈现（`src/features/workbench/clarification-panel.tsx`，U-01）：`missing_target` 显示工单号输入框（与后端同一格式，转大写），提交后以 `handling=auto` 和 `resolved_ticket_key` 重发**用户原话**，动作仍由原话决定；`missing_action` 给出服务端建议的只读选项（如“查看 IT-101 进度”），该选项的 `input` 作为新的一轮发送、原来的未发送问题被移除；每种澄清都有“取消”。
- 用户输入“算了 / 不用了 / 取消”时服务端返回 `clarification_cancelled`：前端移除这句和被取消的未发送问题，不把文字退回输入框，并显示服务端提示。`route_decided.resolved_ticket_key` 存在且进入任务时，提示“已按上文理解为工单 …”。
- 任务链路返回 `permission_denied` 且带 `fallback_handling: "answer"`（无写权限、所选任务库不可用）时，消息流保留原问题并提供“改为查资料”和“取消”：前者以 `handling=answer` 重提同一问题，不重复创建任务；后者把问题退回输入框。不带 `fallback_handling` 的拒绝仍只显示错误。

### 回答等待与反馈

- 知识问答在消息区显示当前处理阶段。收到 Chat `done` 后，工作台从会话详情中按 `message_id` 读取已保存的回答，同时展示正文、引用与适用的反馈入口。
- 最终消息读取失败时，用户可以重新加载回答。断线后可以重新检查本轮已保存的结果。这两个操作只读取会话。取消请求尚未确认时显示「正在停止生成…」。

- 最终核验为 supported 的回答显示“有帮助 / 没解决”评分（`kind=answer_rating`）。
- 拒答、覆盖不全、核验不可用、生成失败或预算拒绝等占位不显示评分和来源，但显示“报告未解决的问题”（`kind=issue_report`，原因为 `wrong_refusal` / `missing_knowledge` / `partial_answer` / `system_error`）。取消占位不显示任何反馈。报告原因菜单按 `verification_reason` 分两组：系统/模型故障原因（含 `context_budget_exhausted`——有检索结果但没有任何完整片段能放进 `max_prompt_tokens`，属配置问题）只提供 `system_error`；其余拒答原因提供知识缺口三项。
- `verification_status=partial` 的部分回答显示“部分回答”标记、保留的引用、评分控件和“报告未解决的问题”。
- 判定规则与 `backend/app/services/feedback_service.py` 的 `allowed_feedback_kinds` 保持一致（`unsupported` → 只报告；`partial` → 评分+报告；拒答/故障原因 → 只报告），两侧同时修改。
- 报告提交后，`POST /feedback` 响应里的 `case` 直接写回该消息的 `feedback_case`，消息下方显示“反馈已受理 / 处理中 / 已解决 / 已关闭”和维护人员的回告（`assistant-message.tsx` 的 `feedbackCaseLabel`）；会话详情 `GET /conversations/{id}` 的 `messages[].feedback_case` 同样渲染。报告人视图只有状态与回告，没有处理备注、负责人或回归细节。

### 反馈受理（工作区页）

- `FeedbackCasesPanel`（`src/features/settings/FeedbackCasesPanel.tsx`）：状态筛选 + 列表 + 详情。详情只呈现被报告的那一轮（用户问题、系统回答与核验、引用定位），不加载会话。
- 受理人操作：问题类别、负责人（只列工作区 owner/admin）、修正后的文档版本 ID、内部备注、给报告人的回告；“用原问题回归”“只检索不生成”“转为评测问题”；按状态提供流转按钮（`transitionActions` 与后端 `TRANSITIONS` 一致），每次流转带新的 `Idempotency-Key`。
- “标记已解决并回告”只有在 `regression_status=passed` 时可点；驳回在任何未关闭状态都可用但必须先填原因；“回归失败”状态可以退回处理中或驳回。详情表单以受理单 id 为 key，未保存的备注/回告不会被回归、转评测等动作触发的刷新冲掉；“保存”只提交改动过的字段，已解决/已驳回的单只能改备注与回告。
- `viewer_role=kb_owner` 时全部控件隐藏并标注只读；队列接口返回 403 时整个区块不渲染（普通成员看不到有这回事）。

## 统一 Inspector

桌面右侧约 380px，移动端为全屏详情：

- Citation（`CitationDetail`，U-02）：当回答包含多个引用时，Inspector 顶部展示来源切换条（`[1]..[n]`）支持直接切换；详情展示知识库、文档、版本、章节/页码、适用状态（I-07），按需请求 `GET /citations/{id}/context` 显示引用块所在章节的连续前后块并高亮引用块（表格块标明）；引用的是旧版本时显示“引用的是第 N 版，文档现已更新到第 M 版”，非 owner 只看到回答时保存的片段，链接改为“查看文档当前版本”（不带旧片段）；来源已删除时只显示保存的片段、不给链接。回答下方按实际核验方式说明（`evidence.ts`：以持久化 `verification_mode` 为准，`llm_batch` 为模型逐条核对、`dev_rules` 明示本地规则模拟、`citation_only` 仅检查引用；缺少方式的历史 `llm_claims_*` 记录不反推为真实模型核验，拒答说明原因），有来源在回答后更新、删除或不再适用时提示去核对。
- Agent：状态、步骤、审批、错误、耗时、成本和结果；工具名统一中文化（如 `search_knowledge`/`search_kb` → 检索知识库、`create_ticket` → 创建工单、`update_ticket` → 更新工单）。待审批时，根据 `approval.agent_step_id` 找到对应步骤并展示“待执行内容”（创建工单：标题/描述/优先级；更新工单：目标工单/状态变更/追加备注；其余工具按参数键值列出），步骤列表标记“当前审批”。参数来自后端已脱敏的 `step.arguments`；找不到对应步骤时禁用“批准”，仅允许拒绝。

drawer/dialog 实现焦点圈定、分层 `Escape` 关闭（`HelpTip` / `DropdownMenu` / 原生 `<dialog>` 优先于底层 `Drawer`，避免连带关闭或卡死焦点）、背景滚动锁、safe-area、弹层内行内报错和关闭后的焦点恢复。Conversation 主列不重复 Inspector 中的技术详情。

## Demo 前端行为

- 登录响应中的 `is_demo` 和 `demo_session_expires_at` 控制 Demo 标识与剩余时间。
- Demo 保留工作台、知识库只读浏览、引用、临时反馈、个人偏好和模拟 Agent。
- Demo 隐藏创建、上传、权限、评测、Memory 修改、系统设置和用户管理入口。
- 模拟任务在审批区、步骤和结果中持续显示“模拟”，成功结果为 `SIM-*`。
- Demo preference 随 `sid` 过期；新登录不会恢复上一次 sid 的正文或偏好。

## 视觉约定

- 浅色冷中性背景（`#f6f7f9`），白色主表面；主品牌色采用克制的深灰钴蓝 Deep Slate Cobalt（`#225696`，`brand-600`），仅用于主操作、选中态与焦点；品牌标使用极简双层折页文档几何 `<BrandMark />` 与同步 `public/favicon.svg`。
- 遵循零 Webfont 门禁（`npm run check:fonts`），正文采用系统无衬线 + CJK 系统字体栈（`PingFang SC` / `Hiragino Sans GB` / `Microsoft YaHei` / `Noto Sans CJK SC`）。
- 交互控件使用项目原生无障碍原语：`Switch`（`role="switch"`）、`Checkbox`（CSS mask）、`Disclosure`（白卡折叠分组）、`HelpTip`（纯悬停与键盘聚焦浮窗说明，不响应点击，基于顶层 popover 实时视口安全定位且避免与 `helperText` 重复文案），不引入第三方 UI 组件库。
- 状态色只表达真实语义：绿色成功、黄色警告、红色失败、蓝色处理中；常规正常状态不在数据列表中堆叠噪音徽章。
- 正文 14px，页标题 22–24px，面板标题 15–16px，辅助信息 12px；字号不随 viewport 缩放；回答区支持标准 Markdown 标题、列表、引用块、代码块与表格渲染。
- 全局 `letter-spacing: 0`，不使用 uppercase 微标签或装饰性 tracking。
- 普通容器和控件使用不超过 8px 圆角；阴影只用于 drawer、dialog、popover 和 Inspector。
- 列表、表格和分组优先于 Card；不嵌套 Card，也不为少量指标创建卡片墙。
- 固定格式控件使用稳定尺寸；长标题、任务摘要、文件名和用户名必须换行或在提供完整详情入口时受控截断，不能与相邻操作重叠。

## 状态与可访问性

- 页面覆盖 loading、empty、error、permission denied、read-only 和 403 状态。
- 输入关联 label、帮助和错误文本；校验失败使用 `aria-invalid` / `aria-describedby`。
- 图标按钮始终提供可访问名称和 tooltip；危险操作使用统一确认 dialog。
- 可保存设置统一显示 dirty、saving、saved、conflict，并通过 navigation guard 保护未保存内容。
- 动效只用于状态变化，并尊重 `prefers-reduced-motion: reduce`。

## 验证

```bash
cd frontend
npm run lint
npm run test:unit
npm run typecheck
npm run build
npm run test:e2e
```

浏览器至少覆盖：

- `1440×900`：完整侧栏、工作台、引用与任务 Inspector。
- `1024×768`：桌面断点和表格/工具栏布局。
- `390×844`：移动导航 drawer、全屏详情和 Composer。
- `320×844`：标题、任务状态、长文本和 starter prompts 无截断或重叠。

还需检查中文输入法、流式响应、断线恢复、会话刷新后的 AgentRun 状态、焦点恢复、背景滚动锁和控制台错误。完整流程见 浏览器冒烟路径，最近一次执行证据见 验收报告。


## 数据与评测中台增量

全局导航增加 `/data` 与 `/eval` 管理入口，Demo 不显示。数据页聚合资产、治理待办、摄入任务和快照；当前服务版本与新候选分别展示。评测页保留即时评测，并加入题目表单/文件导入、冻结版本导出、后台任务、逐题结果、对比、人工复核与自动规则。普通 KB 读者浏览结果，KB owner/admin 执行管理操作，模型消费仍由后端单独校验。

移动页面保留可横向滚动的指标表，原始 JSON 放入高级详情。截图、实际队列闭环与验证边界见 验收报告。

2026-11-04 独立审计后，数据与评测中台统一使用共享 SectionTabs、白色内容面、状态徽章与单层列表。编辑草稿、运行、规则分别保有选择状态；未保存/未加入问题阻止发布，保存期间锁定编辑，会话内恢复未保存内容，只读浏览不改编辑缓存。规则展示可辨识的题集/版本/快照/负责人；任务先展示执行与质量状态，再按需展开指标和逐题诊断。当前截图及实际验收范围见 中台审计与页面验收。


## 2026-11 核心任务状态合同

- 新结果的 `no_context` 仅说明本轮未检索到可用片段；旧 no_context 且 mode 未保存的说明保持历史原因不确定。有候选资料但生成拒答或没有覆盖问题的终态为 `answer_not_grounded`。两者均保留未解决问题反馈，不把候选当成已验证引用。没有可交付主张的纯拒答为 unsupported，新旧纯拒答正文只显示问题报告，不显示部分回答或答案评分。统计的空检索分母仍为全部问题，分子不含 `answer_not_grounded`。
- 核验方式在 `done.verification_mode` 与最终会话 Message 中一致，刷新后保持；旧记录为空。增加此字段需先运行数据库迁移 `20261120_0053`。它表示执行方式，不代表真实模型质量验收。
- Provider 前置配置/凭据错误通过 SSE `error` 返回稳定 `code`、`capability` 和处理说明；预检阶段草稿保留，路由及写入前终止；预检之后发生配置竞态时，由协调器保存可回看的配置失败消息，保留已提交的问题。摄入同类错误提示平台管理员检查配置，通过检测后才重新解析，未知故障不默认归咎文件损坏。
- 会话任务和 Inspector 订阅同一 `agent-run/userId/runId` 查询。详情关闭仍每 2.5 秒刷新未终结任务，终态停止；读取错误标记上次结果并重试。审批/取消同步同一缓存，摘要不把审批责任指向当前读者。
- 文档行复用 reviewQueue 显示待发布 vN、仍生效的 vM，并直接进入版本验收；技术完成与业务发布分开。
- Drawer 在 portal 已挂载时设置焦点，关闭时恢复仍存在的触发点；不以未取消的延时恢复抢回焦点。开发/生产、320/390 像素的证据见 修复验收。
