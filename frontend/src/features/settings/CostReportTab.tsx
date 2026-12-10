import type { WorkspaceAiPolicy } from "@/lib/api/types";
import type { WorkspaceCostRow } from "@/lib/api/domains/workspaces";
import { usd } from "./settings-constants";

const PURPOSE_LABELS: Record<string, string> = {
  chat: "对话生成",
  router: "检索与路由规划",
  query_rewrite: "查询改写",
  verifier: "引用核对",
  embedding: "语义向量",
  rerank: "检索精排",
  contextualizer: "入库背景补全",
  graph: "知识图谱抽取",
  vision: "视觉识图",
  ocr: "文字识别",
  agent: "任务执行",
  eval: "离线评测",
};

const BILLING_MODE_LABELS: Record<string, string> = {
  per_token: "按 Token 计费",
  per_request: "按次计费",
  subscription: "订阅影子价",
};

const COST_BASIS_LABELS: Record<string, string> = {
  provider_price: "供应商报价",
  shadow_price: "影子估价",
  catalog: "内置价格目录",
  custom: "自定义单价",
};

export function CostReportTab({
  policy,
  costs,
  total,
}: {
  policy: WorkspaceAiPolicy;
  costs: WorkspaceCostRow[];
  total: number;
}) {
  return (
    <div className="space-y-5">
      <section className="grid divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-white sm:grid-cols-3 sm:divide-x sm:divide-y-0">
        <div className="p-5">
          <p className="text-xs text-slate-500">今日工作区预算</p>
          <p className="mt-2 font-mono text-xl font-semibold tabular-nums text-slate-950">
            {policy.daily_budget ? usd.format(policy.daily_budget) : "未设置"}
          </p>
        </div>
        <div className="p-5">
          <p className="text-xs text-slate-500">已结算模型成本</p>
          <p className="mt-2 font-mono text-xl font-semibold tabular-nums text-slate-950">{usd.format(total)}</p>
        </div>
        <div className="p-5">
          <p className="text-xs text-slate-500">当前输出方案</p>
          <p className="mt-2 text-xl font-semibold tabular-nums text-slate-950">{policy.max_output_tokens} token</p>
        </div>
      </section>

      <section className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="border-b border-slate-200 px-5 py-4">
          <h2 className="text-base font-semibold text-slate-950">成本明细</h2>
          <p className="mt-1 text-sm text-slate-600">按调用用途和模型汇总；任务执行明细可在工作台任务详情中查看。</p>
        </div>
        {costs.length ? (
          <div className="divide-y divide-slate-100 px-5">
            {costs.map((row, index) => (
              <div key={`${row.purpose}-${row.model}-${index}`} className="grid gap-2 py-4 text-sm sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-center">
                <span className="min-w-0 break-words text-slate-800">
                  {PURPOSE_LABELS[row.purpose] ?? row.purpose}
                  <span className="mt-0.5 block text-xs text-slate-500">
                    {BILLING_MODE_LABELS[row.billing_mode] ?? row.billing_mode} · {COST_BASIS_LABELS[row.cost_basis] ?? row.cost_basis}
                  </span>
                </span>
                <span className="min-w-0 break-all font-mono text-xs text-slate-600">{row.model} · {row.calls} 次</span>
                <span className="shrink-0 font-mono font-semibold tabular-nums text-slate-950">
                  {row.currency === "USD" ? usd.format(row.cost) : `${row.cost} ${row.currency}`}
                </span>
              </div>
            ))}
          </div>
        ) : (
          <p className="px-5 py-6 text-sm text-slate-500">尚无已结算成本。完成一次真实模型调用后，这里会显示用途、模型与金额。</p>
        )}
      </section>
    </div>
  );
}
