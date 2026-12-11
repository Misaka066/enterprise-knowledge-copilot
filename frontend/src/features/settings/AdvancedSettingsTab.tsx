"use client";

import type { AppSettings, ProviderConnection } from "@/lib/api/types";
import { Alert } from "@/components/ui/alert";
import { Disclosure } from "@/components/ui/disclosure";
import { HelpTip, type HelpTipTone } from "@/components/ui/help-tip";
import { Input, Select } from "@/components/ui/input";
import { Switch } from "@/components/ui/toggle";
import { RedactionAllowlistFields, withAllowlistDefaults } from "./redaction-allowlist-fields";
import { FallbackRoutesEditor } from "./fallback-routes-editor";
import { ModelCombobox } from "./model-combobox";

const switches: ReadonlyArray<readonly [keyof AppSettings, string, string, string, HelpTipTone?]> = [
  [
    "enable_query_rewrite",
    "自动优化查询",
    "补全口语化与多轮追问表述，建议开启。",
    "用户提问较口语或带有上下文指代（如「它怎么申请」）时，先自动改写为完整检索句，同时保留原始报错码与专有标识符。",
  ],
  [
    "enable_verifier",
    "回答引用核对",
    "逐句核对回答是否有原文依据，建议开启。",
    "生成回答后自动检查每条结论是否对应检索片段并保留 [1][2] 引用，显著降低编造风险。",
  ],
  [
    "enable_regenerate",
    "不可靠时重新生成",
    "核对不通过时补查重写，仍无依据则拒答。",
    "当引用核对发现依据不足或漏答子问题时，自动重试一次检索与生成。会降低首字流式输出速度并增加一次模型调用。",
    "caution",
  ],
  [
    "enable_lexical_anchor_expansion",
    "按需专业词补充",
    "复杂追问或纠错重查时补充目录术语。",
    "参考知识库文档与章节目录，为关键词通道自动补充专有名词、制度简称或报错码（Lexical Anchors）；普通单轮简单提问不触发，零额外耗时。",
  ],
  [
    "enable_llm_contextualizer",
    "入库背景补全",
    "入库时为片段生成背景句与口语别名。",
    "解析文档时调用模型为每个片段补充一句背景及常见口语检索词，能提升口语化提问命中率，但会增加文档入库阶段的模型费用。",
    "caution",
  ],
  [
    "enable_agentic",
    "智能多轮检索（Agentic RAG）",
    "资料不足时自动拆解问题并多轮补查。",
    "允许助手先评估首轮找到的资料是否够用；若不够，自动拆分多个子问题再查一轮，适合跨文档对比和复杂流程问答。",
  ],
  [
    "enable_graphrag",
    "知识图谱增强（GraphRAG）",
    "结合实体关系图补充跨文档关联。",
    "利用文档中抽取出的实体与关系网络辅助跨文档检索；仅在需要大范围梳理制度或项目关联时建议开启，会增加维护与查询开销。",
    "caution",
  ],
  [
    "graph_auto_build",
    "自动构建知识图谱",
    "文档发布后后台自动刷新知识库图谱。",
    "开启后每次文档发布都会自动更新知识图谱；未开启 GraphRAG 时保持关闭可节省模型调用。",
  ],
];

type Props = {
  draft: AppSettings;
  connections: ProviderConnection[];
  onChange: (draft: AppSettings) => void;
};

export function AdvancedSettingsTab({ draft, connections, onChange }: Props) {
  const set = <K extends keyof AppSettings>(key: K, value: AppSettings[K]) => onChange({ ...draft, [key]: value });
  const embeddingConnection = connections.find((item) => item.id === draft.embedding_connection_id) ?? null;
  const rerankConnection = connections.find((item) => item.id === draft.rerank_connection_id) ?? null;
  const llmConnection = connections.find((item) => item.id === draft.llm_connection_id) ?? null;
  const routerUsesPrimaryConnection = !draft.router_provider && !draft.router_base_url;
  return (
    <div className="space-y-3.5">
      <Alert variant="warning">系统级检索与模型设置会影响所有工作区。修改 Embedding 模型或连接后，需要重新索引相关知识库才能生效。</Alert>

      <Disclosure open title="检索与知识库模型" bodyClassName="grid gap-4 md:grid-cols-2">
        <Select
          label="向量模型连接（Embedding）"
          tooltip="把文档和提问转换成语义向量的模型服务，用来「按意思找资料」。更换后需重新索引已有知识库。"
          tooltipTone="caution"
          value={draft.embedding_connection_id ?? ""}
          onChange={(event) => set("embedding_connection_id", event.target.value || null)}
        >
          <option value="">兼容旧配置</option>
          {connections.filter((item) => item.capabilities.includes("embedding")).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
        <ModelCombobox
          label="向量模型名称（Embedding）"
          tooltip="具体使用的向量模型标识（如 qwen3-embedding）。切换不同模型会改变向量维度或语义空间，修改后需重新索引知识库。"
          tooltipTone="caution"
          connection={embeddingConnection}
          value={draft.embedding_model}
          onChange={(value) => set("embedding_model", value)}
        />
        <Select
          label="精排模型连接（Reranker）"
          tooltip="对语义和关键词初筛出来的候选片段做二次精细打分，能明显提高最相关原文排在前面的概率。"
          value={draft.rerank_connection_id ?? ""}
          onChange={(event) => set("rerank_connection_id", event.target.value || null)}
        >
          <option value="">不使用连接池</option>
          {connections.filter((item) => item.capabilities.includes("rerank")).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
        <ModelCombobox
          label="精排模型名称（Reranker）"
          tooltip="具体使用的精排模型名称（如 bge-reranker-v2-m3）。未配置精排连接时此项不生效。"
          connection={rerankConnection}
          value={draft.rerank_model}
          onChange={(value) => set("rerank_model", value)}
        />
        <FallbackRoutesEditor
          title="精排备选模型与自动切换供应商"
          description="主精排供应商超时、限流、熔断或鉴权失败时，按顺序自动切换至以下备选供应商。"
          tooltip="最多配置 5 个备选精排供应商与模型。每个备选连接拥有独立熔断状态与计价，主精排异常时自动顺延尝试。"
          capability="rerank"
          routes={draft.rerank_fallback_routes ?? []}
          connections={connections}
          primaryConnectionId={draft.rerank_connection_id}
          onChange={(next) => set("rerank_fallback_routes", next)}
        />
        <Select
          label="全文索引模式"
          tooltip="决定关键词检索（FTS）在入库时如何建索引。推荐「分权洁净索引」：分别给文件名、标题、正文和口语别名加权，避免文档开头摘要反复干扰关键词命中。"
          value={draft.fts_index_mode ?? "weighted_clean"}
          onChange={(event) => set("fts_index_mode", event.target.value as NonNullable<AppSettings["fts_index_mode"]>)}
        >
          <option value="weighted_clean">分权洁净索引（推荐）</option>
          <option value="legacy_contextual">旧版上下文摘录（兼容）</option>
        </Select>
        <Select
          label="关键词排序算法"
          tooltip="决定关键词搜索的打分规则。推荐「BM25 + 同小节聚合」：自动提高稀有专业词权重，并联合统计同一小节内多段共同命中的词汇。"
          value={draft.keyword_search_mode ?? "bm25_section"}
          onChange={(event) => set("keyword_search_mode", event.target.value as NonNullable<AppSettings["keyword_search_mode"]>)}
        >
          <option value="bm25_section">BM25 + 同小节聚合（推荐）</option>
          <option value="legacy_ts_rank">旧版 ts_rank_cd（兼容）</option>
        </Select>
        <Input
          label="同小节聚合权重"
          tooltip="关键词打分时，参考同一小节内其他片段共同命中词汇的比例。设为 0 表示只按单片打分；调高更利于前提与操作步骤分散在同一小节不同段落的文档。"
          type="number"
          min={0}
          max={0.8}
          step={0.05}
          value={draft.keyword_section_weight ?? 0.35}
          onChange={(event) => set("keyword_section_weight", Number(event.target.value))}
          helperText="0–0.8，默认 0.35"
        />
        <Input
          label="语义初筛条数"
          tooltip="按意思相似（向量检索）先召回多少条候选片段参与综合排序，默认 30。调太小可能漏掉相关资料，调太大仅略微增加排序耗时。"
          type="number"
          min={1}
          max={100}
          value={draft.vector_top_k}
          onChange={(event) => set("vector_top_k", Number(event.target.value))}
        />
        <Input
          label="关键词初筛条数"
          tooltip="按字面关键词（BM25）先召回多少条候选片段参与综合排序，默认 30。对精确查找错误码、表单号和专有名词最有效。"
          type="number"
          min={1}
          max={100}
          value={draft.keyword_top_k}
          onChange={(event) => set("keyword_top_k", Number(event.target.value))}
        />
        <Input
          label="RRF 融合平滑系数"
          tooltip="仅在使用 RRF（倒数排名融合）合并语义与关键词结果时生效的平滑常数（默认 60）。数值越大，排名靠后的候选越容易拿到权重；常规场景保持默认 60 即可。"
          type="number"
          min={1}
          max={500}
          value={draft.rrf_k}
          onChange={(event) => set("rrf_k", Number(event.target.value))}
        />
        <Input
          label="精排后保留条数"
          tooltip="综合排序或 Reranker 精排后，最终保留进入回答筛选池的候选片段数，默认 8。"
          type="number"
          min={1}
          max={50}
          value={draft.rerank_top_k}
          onChange={(event) => set("rerank_top_k", Number(event.target.value))}
        />
        <Input
          label="精排候选池条数"
          tooltip="启用 Reranker 时每个查询送进精排器的候选条数，默认 24；设为 0 表示沿用精排后保留条数。未开启精排时不生效。"
          type="number"
          min={0}
          max={100}
          value={draft.rerank_pool_size ?? 24}
          onChange={(event) => set("rerank_pool_size", Number(event.target.value))}
          helperText="默认 24，仅开启精排时生效"
        />
      </Disclosure>

      <Disclosure open title="生成模型默认值" bodyClassName="grid gap-4 md:grid-cols-2">
        <Select
          label="默认对话模型连接"
          tooltip="工作区没有单独指定模型时，系统默认用于生成回答的大模型服务连接。"
          value={draft.llm_connection_id ?? ""}
          onChange={(event) => set("llm_connection_id", event.target.value || null)}
        >
          <option value="">兼容旧配置</option>
          {connections.filter((item) => item.capabilities.includes("llm")).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
        <ModelCombobox
          label="默认对话模型名称"
          tooltip="工作区未覆盖时默认调用的具体模型名称。"
          connection={llmConnection}
          value={draft.llm_model}
          onChange={(value) => set("llm_model", value)}
        />
        <FallbackRoutesEditor
          title="对话备选模型与自动切换供应商"
          description="当主对话供应商超时、限流（429）、服务端错误（5xx）、熔断或鉴权/欠费异常时，在输出首个字前按顺位自动切换至备选供应商。"
          tooltip="平台级默认备选链（最多 5 条）。所有未单独覆盖的工作区会自动继承；若工作区在「AI 策略」中配置了工作区备用连接，将优先尝试工作区备用，再顺延至平台备选链。"
          capability="llm"
          routes={draft.llm_fallback_routes ?? []}
          connections={connections}
          primaryConnectionId={draft.llm_connection_id}
          onChange={(next) => set("llm_fallback_routes", next)}
        />
        <Input
          label="新工作区默认最大输出"
          tooltip="新创建工作区单次回答允许生成的最大长度（单位 Token；1 个汉字约 1 Token，1 个英文词约 1.3 Token），可在各工作区「AI 策略」中单独覆盖。"
          type="number"
          min={256}
          max={16384}
          value={draft.llm_max_output_tokens}
          onChange={(event) => set("llm_max_output_tokens", Number(event.target.value))}
          helperText="默认 4096 Token"
        />
        <Select
          label="意图路由独立 Provider"
          tooltip="控制首轮问答/任务分类所用的独立模型提供方。留空表示沿用主会话模型；可单独切到本地 Ollama 降低开场延迟与费用。"
          value={draft.router_provider ?? ""}
          onChange={(event) => set("router_provider", event.target.value as NonNullable<AppSettings["router_provider"]>)}
        >
          <option value="">沿用主会话模型（默认）</option>
          <option value="ollama">Ollama 本地小模型</option>
          <option value="openai">OpenAI 兼容接口</option>
          <option value="dev">离线 Dev 模式</option>
        </Select>
        <ModelCombobox
          label="意图路由模型名称"
          tooltip="意图路由单独调用的模型名（如 qwen3:4b）；留空则沿用主会话模型名称。"
          connection={routerUsesPrimaryConnection ? llmConnection : null}
          placeholder="留空沿用主会话模型"
          helperText={routerUsesPrimaryConnection && llmConnection ? "可从主连接模型下拉选择，或留空沿用主会话模型。" : "留空沿用主会话模型"}
          value={draft.router_model ?? ""}
          onChange={(value) => set("router_model", value)}
        />
        <Input
          label="意图路由 Base URL"
          tooltip="仅在配置独立路由服务地址时填写；选择 Ollama 且留空时默认访问 http://localhost:11434。独立地址不会透传主会话密钥。"
          placeholder="例如 http://localhost:11434"
          value={draft.router_base_url ?? ""}
          onChange={(event) => set("router_base_url", event.target.value)}
        />
      </Disclosure>

      <Disclosure title="文档解析" bodyClassName="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <Select
          label="默认解析方案"
          tooltip="控制上传 PDF 等文档时的文字与版式提取策略。「自动」会按页面是否含多栏、表格或扫描件动态选择；日常推荐保持「自动」或「均衡」。"
          value={draft.parser_profile}
          onChange={(event) => set("parser_profile", event.target.value as AppSettings["parser_profile"])}
        >
          <option value="auto">自动（按 PDF 复杂度选路，推荐）</option>
          <option value="fast">快速（纯文本优先）</option>
          <option value="balanced">均衡（保留标题与表格）</option>
          <option value="high_accuracy">高精度（复杂版式与扫描件）</option>
        </Select>
        <Select
          label="视觉模型连接（Vision）"
          tooltip="遇到扫描件、流程图或图片页时，用于直接看图理解内容的多模态大模型服务连接。"
          value={draft.vision_connection_id ?? ""}
          onChange={(event) => set("vision_connection_id", event.target.value || null)}
        >
          <option value="">兼容旧配置</option>
          {connections.filter((item) => item.capabilities.includes("vision")).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
        <Select
          label="文字识别连接（OCR）"
          tooltip="专门用于从扫描 PDF 或图片中提取纯文字的 OCR 服务连接。"
          value={draft.ocr_connection_id ?? ""}
          onChange={(event) => set("ocr_connection_id", event.target.value || null)}
        >
          <option value="">兼容旧配置</option>
          {connections.filter((item) => item.capabilities.includes("ocr")).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </Select>
        <Input
          label="单文档最多视觉调用"
          tooltip="每篇文档解析时最多允许调用视觉模型识别多少页，防止整本扫描 PDF 产生过高费用。"
          tooltipTone="caution"
          type="number"
          min={0}
          max={100}
          value={draft.max_vision_calls_per_document}
          onChange={(event) => set("max_vision_calls_per_document", Number(event.target.value))}
        />
        <div className="flex min-w-0 items-center justify-between gap-4 rounded-lg border border-slate-200 bg-slate-50/70 px-3.5 py-3 md:col-span-2">
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1">
              <label htmlFor="enable-vision-fallback" className="cursor-pointer text-sm font-medium text-slate-900">
                扫描页视觉识别
              </label>
              <HelpTip
                label="扫描页视觉识别"
                tone="caution"
                content="当 PDF 页面几乎提取不到可选中文字时，自动调用 Vision/OCR 补读页面内容。会增加解析耗时和模型费用。"
              />
            </div>
            <p className="mt-0.5 text-xs text-slate-500">低文本页面自动补读，按页计费。</p>
          </div>
          <Switch
            id="enable-vision-fallback"
            label="扫描页视觉识别"
            checked={draft.enable_vision_fallback}
            onChange={(event) => set("enable_vision_fallback", event.target.checked)}
          />
        </div>
      </Disclosure>

      <Disclosure title="脱敏白名单（平台默认）" bodyClassName="space-y-3">
        <p className="text-xs leading-relaxed text-slate-600">列入白名单的公司联系方式在解析时保留原文，其余敏感信息照常脱敏；修改仅对后续解析版本生效。</p>
        <RedactionAllowlistFields idPrefix="platform-allowlist" value={withAllowlistDefaults(draft.redaction_allowlist)} onChange={(value) => set("redaction_allowlist", value)} />
      </Disclosure>

      <Disclosure title="智能增强" bodyClassName="grid gap-x-6 gap-y-2 pt-2 md:grid-cols-2">
        {switches.map(([key, label, description, tooltip, tone]) => {
          const controlId = `advanced-switch-${key}`;
          return (
            <div key={key} className="flex items-start justify-between gap-4 border-b border-slate-100 py-3">
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1">
                  <label htmlFor={controlId} className="cursor-pointer text-sm font-medium text-slate-900">
                    {label}
                  </label>
                  <HelpTip label={label} content={tooltip} tone={tone} />
                </div>
                <p className="mt-0.5 text-xs leading-relaxed text-slate-500">{description}</p>
              </div>
              <Switch
                id={controlId}
                label={label}
                className="mt-0.5"
                checked={Boolean(draft[key])}
                onChange={(event) => set(key, event.target.checked)}
              />
            </div>
          );
        })}
        <div className="min-w-0 pt-2">
          <Input
            label="生成最多使用证据片段"
            tooltip="最终送给大模型用来组织回答的检索命中片段上限（默认 6）。适当调高可覆盖更多信息，但会增加提示词长度和单次费用。"
            type="number"
            min={1}
            max={50}
            value={draft.max_generation_context_chunks}
            onChange={(event) => set("max_generation_context_chunks", Number(event.target.value))}
          />
        </div>
        <div className="min-w-0 pt-2">
          <Input
            label="同章节邻段补充数量"
            tooltip="设为 1–2 时，命中操作步骤片段后会自动把同一小节内紧邻的前后片段一起带给模型，防止前提条件或例外说明丢失；邻段走独立补充名额，不会挤掉其他检索命中（受总资料 Token 预算约束）。"
            type="number"
            min={0}
            max={20}
            value={draft.neighbor_expansion_chunks ?? 0}
            onChange={(event) => set("neighbor_expansion_chunks", Number(event.target.value))}
            helperText="0 关闭，范围 0–20"
          />
        </div>
      </Disclosure>

      <Disclosure title="平台兼容配置与计价" bodyClassName="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <Input
          label="兼容接口类型（LLM Provider）"
          tooltip="旧版直连模式下的模型服务商标识（如 openai、ollama、dev）；仅在未选择「默认对话模型连接」时生效。"
          value={draft.llm_provider}
          onChange={(event) => set("llm_provider", event.target.value)}
        />
        <Input
          label="兼容接口地址（Base URL）"
          tooltip="旧版直连模式下调用对话模型 API 的基础 URL 地址。"
          value={draft.llm_base_url}
          onChange={(event) => set("llm_base_url", event.target.value)}
        />
        <Input
          label="每日平台消费上限（USD）"
          tooltip="整个平台每天所有工作区合计可消耗的模型费用硬上限（美元），达到后将统一熔断模型调用以防超支。"
          tooltipTone="caution"
          type="number"
          min={0}
          value={draft.max_daily_model_cost}
          onChange={(event) => set("max_daily_model_cost", Number(event.target.value))}
        />
        <Select
          label="计价方式"
          tooltip="决定预算网关如何估算费用。「内置目录」优先按平台批准的价格目录计费；「自定义单价」按右侧填写的统一单价估算。"
          value={draft.llm_pricing_mode}
          onChange={(event) => set("llm_pricing_mode", event.target.value as AppSettings["llm_pricing_mode"])}
        >
          <option value="catalog">内置目录</option>
          <option value="custom">自定义单价</option>
        </Select>
        <Input
          label="输入单价（每百万 Token）"
          tooltip="自定义计价模式下，每向模型发送 100 万个输入 Token 的预估价格（美元）。"
          type="number"
          min={0}
          value={draft.llm_input_cost_per_million}
          disabled={draft.llm_pricing_mode !== "custom"}
          onChange={(event) => set("llm_input_cost_per_million", Number(event.target.value))}
        />
        <Input
          label="输出单价（每百万 Token）"
          tooltip="自定义计价模式下，模型每生成 100 万个输出 Token 的预估价格（美元）。"
          type="number"
          min={0}
          value={draft.llm_output_cost_per_million}
          disabled={draft.llm_pricing_mode !== "custom"}
          onChange={(event) => set("llm_output_cost_per_million", Number(event.target.value))}
        />
      </Disclosure>
    </div>
  );
}
