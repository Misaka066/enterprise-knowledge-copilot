"use client";

import type { FallbackRoute, ProviderConnection, WorkspaceAiPolicy } from "@/lib/api/types";
import { Alert } from "@/components/ui/alert";
import { Input, Select } from "@/components/ui/input";
import { StatusBadge } from "@/components/ui/status-badge";
import { ModelCombobox } from "./model-combobox";
import { policyPresets, providerKindLabels, usd } from "./settings-constants";

type Props = {
  policy: WorkspaceAiPolicy;
  connections: ProviderConnection[];
  platformFallbackRoutes?: FallbackRoute[];
  canEdit: boolean;
  isPlatformAdmin: boolean;
  validationError: string;
  update: <K extends keyof WorkspaceAiPolicy>(key: K, value: WorkspaceAiPolicy[K]) => void;
};

export function WorkspacePolicyTab({
  policy,
  connections,
  platformFallbackRoutes = [],
  canEdit,
  isPlatformAdmin,
  validationError,
  update,
}: Props) {
  const readyConnections = connections.filter(
    (item) => item.status === "ready" && item.capabilities.includes("llm"),
  );
  const primaryConnection = connections.find((item) => item.id === policy.primary_connection_id);
  const fallbackConnection = connections.find((item) => item.id === policy.fallback_connection_id);
  const effectiveFailoverChain = [
    ...(policy.fallback_connection_id && policy.fallback_model.trim()
      ? [{ label: `${fallbackConnection?.name ?? "工作区备用连接"} / ${policy.fallback_model.trim()}`, source: "工作区优先备选" }]
      : []),
    ...platformFallbackRoutes
      .filter((item) => item.connection_id && item.model.trim())
      .map((item, idx) => {
        const conn = connections.find((c) => c.id === item.connection_id);
        return {
          label: `${conn?.name ?? "平台连接"} / ${item.model.trim()}`,
          source: `平台备选 ${idx + 1}`,
        };
      }),
  ];

  return (
    <div className="space-y-6">
      {!canEdit && <Alert variant="info">您可以查看当前策略，只有工作区 owner/admin 可以修改。</Alert>}
      {!readyConnections.length && (
        <Alert variant="warning">
          {isPlatformAdmin ? "尚无检测可用的生成模型连接，请先前往「模型与连接」创建并检测。" : "尚无可用模型连接，请联系平台管理员配置。"}
        </Alert>
      )}

      <section aria-labelledby="readiness-heading" className="overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="flex flex-wrap items-start justify-between gap-4 border-b border-slate-200 px-5 py-4">
          <div>
            <h2 id="readiness-heading" className="text-base font-semibold text-slate-950">可用模型连接</h2>
            <p className="mt-1 text-sm text-slate-600">工作区直接复用平台已验证连接，无需管理密钥。</p>
          </div>
          <StatusBadge variant={readyConnections.length ? "success" : "warning"}>
            {readyConnections.length ? `${readyConnections.length} 个连接可用` : "等待平台配置"}
          </StatusBadge>
        </div>
        {readyConnections.length ? (
          <div className="divide-y divide-slate-100 px-5">
            {readyConnections.slice(0, 4).map((connection) => (
              <div key={connection.id} className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 py-3 text-sm">
                <span className="min-w-0 truncate font-medium text-slate-900">{connection.name}</span>
                <span className="shrink-0 text-slate-600">{providerKindLabels[connection.kind]} · {connection.available_models.length || "手动"} 个模型</span>
              </div>
            ))}
          </div>
        ) : null}
      </section>

      <section aria-labelledby="preset-heading" className="rounded-lg border border-slate-200 bg-white p-5">
        <h2 id="preset-heading" className="text-base font-semibold text-slate-950">输出方案</h2>
        <p className="mt-1 text-sm text-slate-600">预设只调整回答长度；检索与安全策略仍由平台统一控制。</p>
        <div className="mt-4 grid gap-3 md:grid-cols-3">
          {policyPresets.map((preset) => {
            const active = policy.max_output_tokens === preset.tokens;
            return (
              <button
                key={preset.id}
                type="button"
                disabled={!canEdit}
                onClick={() => update("max_output_tokens", preset.tokens)}
                className={`min-h-28 min-w-0 rounded-lg border p-4 text-left transition-colors disabled:cursor-not-allowed disabled:opacity-60 ${active ? "border-brand-500 bg-brand-50/80" : "border-slate-200 bg-white hover:border-slate-300 hover:bg-slate-50/70"}`}
              >
                <span className="flex items-center justify-between gap-3">
                  <span className="text-sm font-semibold text-slate-950">{preset.label}</span>
                  {preset.id === "balanced" && <StatusBadge variant="info" dot={false}>推荐</StatusBadge>}
                </span>
                <span className="mt-2 block text-xs leading-relaxed text-slate-600">{preset.description}</span>
                <span className="mt-2 block font-mono text-xs text-slate-700">最多 {preset.tokens} token</span>
              </button>
            );
          })}
        </div>
        <Input
          containerClassName="mt-4 max-w-xs"
          label="自定义最大输出"
          tooltip="限制单次回答最多生成多长（单位 Token，1 个汉字约 1 Token）。值越高回答越详尽，但单次预算预留和等待时间也越高。"
          type="number"
          min={256}
          max={16384}
          step={256}
          value={policy.max_output_tokens}
          disabled={!canEdit}
          onChange={(event) => update("max_output_tokens", Number(event.target.value))}
          helperText={policy.max_output_tokens === 2048 ? "当前值偏短，推荐升级到 4096。" : "范围 256–16384"}
        />
      </section>

      <section aria-labelledby="policy-heading" className="rounded-lg border border-slate-200 bg-white p-5">
        <h2 id="policy-heading" className="text-base font-semibold text-slate-950">模型与预算保护</h2>
        <div className="mt-4 grid gap-4 md:grid-cols-2">
          <Select
            label="日常使用的连接"
            tooltip="本工作区平时问答优先使用的模型服务连接；留空时自动沿用平台默认对话模型，选择连接后需同时填写模型。"
            value={policy.primary_connection_id ?? ""}
            disabled={!canEdit}
            onChange={(event) => { update("primary_connection_id", event.target.value || null); update("primary_model", ""); }}
          >
            <option value="">沿用平台默认</option>
            {readyConnections.map((connection) => <option key={connection.id} value={connection.id}>{connection.name}</option>)}
          </Select>
          <ModelCombobox
            label="日常使用的模型"
            connection={primaryConnection}
            value={policy.primary_model}
            disabled={!canEdit || !primaryConnection}
            onChange={(value) => update("primary_model", value)}
          />
          <Select
            label="备选供应商连接（故障自动切换 / 预算降级）"
            tooltip="当日常连接出现超时、限流、熔断、鉴权/欠费异常时自动切换至此连接；若配置了每日预算，消费达到节省模式比例后也会自动降级至此连接。留空则继承「检索策略」中的平台备选链。"
            value={policy.fallback_connection_id ?? ""}
            disabled={!canEdit}
            onChange={(event) => { update("fallback_connection_id", event.target.value || null); update("fallback_model", ""); }}
          >
            <option value="">沿用平台备选链（不单独指定）</option>
            {readyConnections.map((connection) => <option key={connection.id} value={connection.id}>{connection.name}</option>)}
          </Select>
          <ModelCombobox
            label="备用模型"
            connection={fallbackConnection}
            value={policy.fallback_model}
            disabled={!canEdit || !fallbackConnection}
            onChange={(value) => update("fallback_model", value)}
          />
          <Input
            label="每日预算（USD）"
            tooltip="本工作区每天允许消耗的模型费用基准线（美元）。设为 0 表示不限制工作区预算。"
            type="number"
            min={0}
            step="0.01"
            value={policy.daily_budget}
            disabled={!canEdit}
            onChange={(event) => update("daily_budget", Math.max(0, Number(event.target.value)))}
            helperText="0 表示不限制"
          />
          <Input
            label="单次回答可使用的资料上限"
            tooltip="每次提问最多向模型发送多少 Token 的知识库证据与对话历史。过低可能截断部分依据，过高会增加单次费用。"
            type="number"
            min={1024}
            max={32000}
            step={256}
            value={policy.max_prompt_tokens}
            disabled={!canEdit}
            onChange={(event) => update("max_prompt_tokens", Number(event.target.value))}
            helperText="默认 6000 token"
          />
          <Input
            label="达到预算多少时进入节省模式（%）"
            tooltip="占每日预算的百分比（1–100，如 80 表示达到每日预算的 80%）。触发后自动切换至备用模型以控制开销。"
            type="number"
            min={1}
            max={100}
            value={policy.soft_threshold_percent}
            disabled={!canEdit}
            onChange={(event) => update("soft_threshold_percent", Number(event.target.value))}
          />
          <Input
            label="达到预算多少时暂停 AI 调用（%）"
            tooltip="占每日预算的百分比（需大于 100，如 120 表示超出预算 20% 时熔断）。触发后暂停生成回答，但知识库检索与历史记录仍可正常查看。"
            tooltipTone="caution"
            type="number"
            min={101}
            max={300}
            value={policy.hard_threshold_percent}
            disabled={!canEdit}
            onChange={(event) => update("hard_threshold_percent", Number(event.target.value))}
          />
        </div>
        <div className="mt-5 space-y-2 rounded-lg border border-brand-200/80 bg-brand-50/50 p-3.5 text-sm leading-relaxed text-slate-700">
          <p>
            {policy.daily_budget > 0
              ? `每日预算为 ${usd.format(policy.daily_budget)}；使用达到 ${usd.format(policy.daily_budget * policy.soft_threshold_percent / 100)} 时切换到备用模型，达到 ${usd.format(policy.daily_budget * policy.hard_threshold_percent / 100)} 时暂停 AI 调用。知识库检索和历史记录仍可访问。`
              : `当前未设置工作区预算上限；日常回答最多生成 ${policy.max_output_tokens} token。`}
          </p>
          <p className="text-xs text-slate-600">
            {effectiveFailoverChain.length
              ? `故障自动切换顺位：${effectiveFailoverChain.map((item) => `${item.label}（${item.source}）`).join(" → ")}`
              : "当前未配置故障备选模型；可在上方指定工作区备用连接，或在「检索策略 → 生成模型默认值」配置平台级多备选供应商链。"}
          </p>
        </div>
        {validationError && <Alert variant="warning" className="mt-4">{validationError}</Alert>}
      </section>
    </div>
  );
}
