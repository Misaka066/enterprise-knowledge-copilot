"use client";

import { FormEvent, useMemo, useState } from "react";
import type { ModelPriceQuote, ProviderConnection, ProviderConnectionDraft } from "@/lib/api/types";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Disclosure } from "@/components/ui/disclosure";
import { Drawer } from "@/components/ui/drawer";
import { EmptyState } from "@/components/ui/empty-state";
import { Input, Select } from "@/components/ui/input";
import { StatusBadge } from "@/components/ui/status-badge";
import { Checkbox } from "@/components/ui/toggle";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  approveModelPrice,
  clearProviderCredential,
  createManualModelPrice,
  createProviderConnection,
  deleteProviderConnection,
  rejectModelPrice,
  replaceProviderCredential,
  syncModelPrices,
  testProviderConnection,
  updateProviderConnection,
} from "@/lib/api/domains/providers";
import { useProviderConnections } from "./use-provider-connections";
import {
  emptyConnectionDraft,
  emptyPriceDraft,
  emptyProbeDraft,
  providerCapabilityLabels,
  providerKindCapabilities,
  providerKindDefaults,
  providerKindLabels,
  providerStatusLabels,
  providerStatusVariant,
} from "./settings-constants";
import type { PriceDraft, ProbeDraft } from "./settings-constants";
import { ModelCombobox } from "./model-combobox";

type Props = { token: string; onError: (message: string) => void; onNotice: (message: string) => void };
type RefreshTarget = "connections" | "prices";
type ActionFeedback<T> = string | ((result: T) => string | { error: string });
type RunAction = <T>(
  run: () => Promise<T>,
  feedback: ActionFeedback<T>,
  refresh?: RefreshTarget,
) => Promise<boolean>;
type ConfirmationRequest = {
  title: string;
  description: string;
  confirmLabel: string;
  requiredText?: string;
  run: () => Promise<unknown>;
  success: string;
  afterSuccess?: () => void;
};
type DrawerState = { mode: "create" } | { mode: "edit"; connectionId: string } | null;

function formatDate(value: string | null) {
  if (!value) return "尚未检测";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function connectionDraftFrom(connection: ProviderConnection): ProviderConnectionDraft {
  return {
    name: connection.name,
    kind: connection.kind,
    base_url: connection.base_url,
    capabilities: [...connection.capabilities],
    catalog_provider_id: connection.catalog_provider_id,
    api_key: "",
  };
}

function discoveryFailed(status: ProviderConnection["model_discovery_status"]) {
  return status !== "ready" && status !== "unsupported";
}

function discoveryFeedback(connection: ProviderConnection, saved: string) {
  if (!discoveryFailed(connection.model_discovery_status)) return `${saved}。`;
  const message = connection.model_discovery_message || connection.last_test_message || "请重新检测连接。";
  return { error: `${saved}，但模型目录刷新失败：${message}` };
}

export function ProviderConnectionsTab({ token, onError, onNotice }: Props) {
  const { connections, priceQuotes, refreshConnections, refreshPrices } = useProviderConnections(token, { connections: true, prices: true });
  const [drawer, setDrawer] = useState<DrawerState>(null);
  const [connectionDraft, setConnectionDraft] = useState<ProviderConnectionDraft>(emptyConnectionDraft);
  const [probeDrafts, setProbeDrafts] = useState<Record<string, ProbeDraft>>({});
  const [priceDrafts, setPriceDrafts] = useState<Record<string, PriceDraft>>({});
  const [fxDrafts, setFxDrafts] = useState<Record<string, string>>({});
  const [credentialDrafts, setCredentialDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [confirmation, setConfirmation] = useState<ConfirmationRequest | null>(null);
  const [drawerError, setDrawerError] = useState("");
  const [confirmError, setConfirmError] = useState("");

  const selectedConnection = useMemo(() => {
    if (drawer?.mode !== "edit") return null;
    return connections.find((connection) => connection.id === drawer.connectionId) ?? null;
  }, [connections, drawer]);

  const selectedQuotes = selectedConnection
    ? priceQuotes.filter((quote) => quote.provider_connection_id === selectedConnection.id)
    : [];

  async function action<T>(
    run: () => Promise<T>,
    feedback: ActionFeedback<T>,
    refresh: RefreshTarget = "connections",
    reportError: (message: string) => void = setDrawerError,
  ): Promise<boolean> {
    setBusy(true);
    reportError("");
    try {
      const result = await run();
      if (refresh === "prices") await refreshPrices();
      else await refreshConnections();
      const outcome = typeof feedback === "function" ? feedback(result) : feedback;
      if (typeof outcome === "string") onNotice(outcome);
      else reportError(outcome.error);
      return true;
    } catch (reason) {
      reportError(reason instanceof Error ? reason.message : "连接操作失败");
      return false;
    } finally {
      setBusy(false);
    }
  }

  function openCreate() {
    setDrawerError("");
    setConnectionDraft({ ...emptyConnectionDraft });
    setDrawer({ mode: "create" });
  }

  function openEdit(connection: ProviderConnection) {
    setDrawerError("");
    setConnectionDraft(connectionDraftFrom(connection));
    setDrawer({ mode: "edit", connectionId: connection.id });
  }

  function closeDrawer() {
    setDrawerError("");
    setDrawer(null);
  }

  function changeConfirmation(request: ConfirmationRequest | null) {
    setConfirmError("");
    setConfirmation(request);
  }

  async function saveConnection(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const payload = {
      name: connectionDraft.name.trim(),
      base_url: connectionDraft.base_url.trim(),
      capabilities: connectionDraft.capabilities,
      catalog_provider_id: connectionDraft.catalog_provider_id?.trim() || null,
    };
    if (!payload.name || !payload.capabilities.length) return;

    if (selectedConnection) {
      const saved = await action(
        () => updateProviderConnection(token, selectedConnection.id, payload),
        (result) => discoveryFeedback(result, "模型连接已更新"),
      );
      if (saved) setConnectionDraft((current) => ({ ...current, ...payload }));
      return;
    }

    const created = await action(
      () => createProviderConnection(token, { ...connectionDraft, ...payload, api_key: connectionDraft.api_key?.trim() || undefined }),
      "模型连接已创建；模型目录检测结果已显示在连接详情中。",
    );
    if (created) {
      setConnectionDraft({ ...emptyConnectionDraft });
      closeDrawer();
    }
  }

  async function addManualPrice(connection: ProviderConnection) {
    const draft = priceDrafts[connection.id] ?? emptyPriceDraft(connection);
    if (!draft.model.trim()) {
      setDrawerError("请填写价格对应的模型名。");
      return;
    }
    await action(
      () => createManualModelPrice(token, {
        provider_connection_id: connection.id,
        model: draft.model.trim(),
        capability: draft.capability,
        billing_mode: draft.billingMode,
        source_currency: draft.currency.trim().toUpperCase(),
        source_input_price: draft.billingMode === "per_token" ? Number(draft.input) : null,
        source_output_price: draft.billingMode === "per_token" ? Number(draft.output || 0) : null,
        source_request_price: draft.billingMode === "per_token" ? null : Number(draft.request),
        // Empty cache prices bill cached input tokens at the input price.
        source_cache_read_price: draft.billingMode === "per_token" && draft.cacheRead.trim() ? Number(draft.cacheRead) : null,
        source_cache_write_price: draft.billingMode === "per_token" && draft.cacheWrite.trim() ? Number(draft.cacheWrite) : null,
        source_ref: draft.sourceRef.trim(),
        cost_basis: draft.costBasis,
      }),
      "手工价格候选已创建，请复核后批准。",
      "prices",
    );
  }

  async function confirmPendingAction() {
    if (!confirmation) return;
    const succeeded = await action(confirmation.run, confirmation.success, "connections", setConfirmError);
    if (succeeded) {
      confirmation.afterSuccess?.();
      changeConfirmation(null);
    }
  }

  const formDisabled = busy || Boolean(selectedConnection?.is_read_only);
  const missingSelectedConnection = drawer?.mode === "edit" && !selectedConnection;
  const connectionTitle = drawer?.mode === "create" ? "新建模型连接" : selectedConnection?.name ?? "模型连接";

  return (
    <>
      <section aria-labelledby="connections-heading" className="min-w-0 overflow-hidden rounded-lg border border-slate-200 bg-white">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-4 py-4 sm:px-5">
          <div>
            <h2 id="connections-heading" className="text-base font-semibold text-slate-950">平台连接</h2>
            <p className="mt-1 text-sm text-slate-600">检测、凭据和价格依据集中在单个连接详情中管理。</p>
          </div>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => void action(() => syncModelPrices(token), "公开价格目录已同步，新价格仍需人工批准。", "prices", onError)}
            >
              同步价格候选
            </Button>
            <Button type="button" size="sm" disabled={busy} onClick={openCreate}>新建连接</Button>
          </div>
        </div>

        {connections.length ? (
          <div className="app-scroller overflow-x-auto">
            <table className="w-full min-w-[38rem] text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50/90 text-xs font-medium text-slate-600">
                <tr>
                  <th className="px-4 py-3 sm:px-5">连接</th>
                  <th className="px-3 py-3">能力</th>
                  <th className="px-3 py-3">状态</th>
                  <th className="px-3 py-3">最近检测</th>
                  <th className="px-4 py-3 text-right sm:px-5">操作</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {connections.map((connection) => (
                  <tr key={connection.id} className="transition-colors hover:bg-slate-50/70">
                    <td className="max-w-[22rem] px-4 py-3 sm:px-5">
                      <p className="font-medium text-slate-950 [overflow-wrap:anywhere]">{connection.name}</p>
                      <p className="mt-0.5 truncate text-xs text-slate-500">
                        {providerKindLabels[connection.kind]}
                        {connection.available_models.length ? ` · ${connection.available_models.length} 个模型` : ""}
                        {connection.is_read_only ? " · 部署环境只读" : ""}
                      </p>
                    </td>
                    <td className="whitespace-nowrap px-3 py-3">
                      <div className="flex flex-wrap gap-1">
                        {connection.capabilities.map((cap) => (
                          <span key={cap} className="rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-700">{providerCapabilityLabels[cap]}</span>
                        ))}
                      </div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-3"><StatusBadge variant={providerStatusVariant(connection.status)}>{providerStatusLabels[connection.status]}</StatusBadge></td>
                    <td className="whitespace-nowrap px-3 py-3 text-xs tabular-nums text-slate-600">{formatDate(connection.last_tested_at)}</td>
                    <td className="whitespace-nowrap px-4 py-3 text-right sm:px-5"><Button type="button" variant="secondary" size="sm" disabled={busy} onClick={() => openEdit(connection)}>配置</Button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState
            title="暂无模型连接"
            description="创建连接后，可在详情中检测模型、保存凭据并管理价格依据。"
            iconType="settings"
            className="m-4"
          />
        )}
      </section>

      <Drawer
        open={Boolean(drawer)}
        title={connectionTitle}
        onClose={() => {
          if (busy) return;
          if (confirmation) changeConfirmation(null);
          else closeDrawer();
        }}
        className="max-w-[38rem] [&>header>h2]:min-w-0 [&>header>h2]:[overflow-wrap:anywhere] [&>header>button]:shrink-0"
      >
        {drawerError ? (
          <div className="sticky top-0 z-10 bg-white px-4 pt-4 sm:px-5">
            <Alert variant="error" className="[overflow-wrap:anywhere]">{drawerError}</Alert>
          </div>
        ) : null}
        <form onSubmit={(event) => void saveConnection(event)} className="space-y-4 p-4 sm:p-5">
          {selectedConnection?.is_read_only ? <Alert variant="info">此连接由部署环境提供，只能查看，不能在页面修改。</Alert> : null}
          <Alert variant="info">模型连接为平台共享配置，所有平台管理员均可查看、测试与维护。</Alert>
          <div className="grid gap-4 sm:grid-cols-2">
            <Input
              label="连接名称"
              value={connectionDraft.name}
              disabled={formDisabled || missingSelectedConnection}
              onChange={(event) => setConnectionDraft({ ...connectionDraft, name: event.target.value })}
              placeholder="例如：OpenAI 主账号"
              required
            />
            <Select
              label="服务类型"
              tooltip="模型供应商所遵循的接口协议。主流云厂商（如通义、DeepSeek、OpenAI 等）通常选择「OpenAI 兼容接口」，内网离线部署选「Ollama」。"
              value={connectionDraft.kind}
              disabled={formDisabled || missingSelectedConnection || Boolean(selectedConnection)}
              onChange={(event) => {
                const kind = event.target.value as ProviderConnection["kind"];
                setConnectionDraft({ ...connectionDraft, kind, ...providerKindDefaults[kind], api_key: "" });
              }}
            >
              {Object.entries(providerKindLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </Select>
            <Input
              containerClassName="sm:col-span-2"
              label="Provider 地址"
              tooltip="模型服务的 API 基础入口（Base URL），通常以 /v1 结尾，例如 https://api.openai.com/v1。本地离线引擎请按实际内网地址填写。"
              value={connectionDraft.base_url}
              disabled={formDisabled || missingSelectedConnection || ["dev", "local_bge"].includes(connectionDraft.kind)}
              onChange={(event) => setConnectionDraft({ ...connectionDraft, base_url: event.target.value })}
              placeholder="https://api.example.com/v1"
            />
            <Input
              containerClassName="sm:col-span-2"
              label="价格目录供应商 ID"
              tooltip="用于在内置价格目录中精确匹配该供应商的模型单价（例如 openai、dashscope）；不填则不会自动套用其他渠道的价格。"
              value={connectionDraft.catalog_provider_id ?? ""}
              disabled={formDisabled || missingSelectedConnection}
              onChange={(event) => setConnectionDraft({ ...connectionDraft, catalog_provider_id: event.target.value || null })}
              placeholder="例如 openai；未知时留空"
            />
          </div>

          {!selectedConnection ? (
            <Input
              label="API Key"
              tooltip="API Key 加密保存至凭据库，提交后不再明文回显，也不会出现在日志或设置导出中。"
              type="password"
              autoComplete="new-password"
              spellCheck={false}
              value={connectionDraft.api_key ?? ""}
              disabled={formDisabled || ["dev", "ollama", "local_bge"].includes(connectionDraft.kind)}
              onChange={(event) => setConnectionDraft({ ...connectionDraft, api_key: event.target.value })}
              placeholder="请输入访问密钥"
            />
          ) : null}

          <fieldset className="border-t border-slate-200 pt-4">
            <legend className="text-xs font-medium text-slate-700">用于哪些能力</legend>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-2">
              {(["llm", "embedding", "rerank", "vision", "ocr"] as const).map((capability) => (
                <label key={capability} className="flex cursor-pointer items-center gap-2 text-sm text-slate-700">
                  <Checkbox
                    disabled={formDisabled || missingSelectedConnection || !providerKindCapabilities[connectionDraft.kind].includes(capability)}
                    checked={connectionDraft.capabilities.includes(capability)}
                    onChange={(event) => setConnectionDraft({
                      ...connectionDraft,
                      capabilities: event.target.checked
                        ? [...connectionDraft.capabilities, capability]
                        : connectionDraft.capabilities.filter((item) => item !== capability),
                    })}
                  />
                  {providerCapabilityLabels[capability]}
                </label>
              ))}
            </div>
          </fieldset>

          {connectionDraft.kind === "dev" && !selectedConnection ? <Alert variant="warning">演示模式不连接真实模型，不能作为生产或真实 Provider 验收结果。</Alert> : null}
          <div className="flex justify-end border-t border-slate-200 pt-4">
            <Button type="submit" loading={busy} disabled={formDisabled || missingSelectedConnection || !connectionDraft.name.trim() || !connectionDraft.capabilities.length}>
              {selectedConnection ? "保存连接" : "创建模型连接"}
            </Button>
          </div>
        </form>

        {selectedConnection ? (
          <ConnectionInspector
            key={selectedConnection.id}
            token={token}
            connection={selectedConnection}
            quotes={selectedQuotes}
            probe={probeDrafts[selectedConnection.id] ?? emptyProbeDraft(selectedConnection)}
            priceDraft={priceDrafts[selectedConnection.id] ?? emptyPriceDraft(selectedConnection)}
            fxDrafts={fxDrafts}
            credential={credentialDrafts[selectedConnection.id] ?? ""}
            busy={busy}
            setProbe={(next) => setProbeDrafts({ ...probeDrafts, [selectedConnection.id]: next })}
            setPrice={(next) => setPriceDrafts({ ...priceDrafts, [selectedConnection.id]: next })}
            setFx={(id, value) => setFxDrafts({ ...fxDrafts, [id]: value })}
            setCredential={(value) => setCredentialDrafts({ ...credentialDrafts, [selectedConnection.id]: value })}
            action={action}
            requestConfirmation={changeConfirmation}
            addManualPrice={() => void addManualPrice(selectedConnection)}
            onDeleted={closeDrawer}
          />
        ) : null}
      </Drawer>

      <div className="contents [overflow-wrap:anywhere]">
        <ConfirmDialog
          open={Boolean(confirmation)}
          title={confirmation?.title ?? ""}
          description={confirmation?.description ?? ""}
          confirmLabel={confirmation?.confirmLabel ?? "确认"}
          requiredText={confirmation?.requiredText}
          busy={busy}
          error={confirmError}
          onConfirm={() => void confirmPendingAction()}
          onClose={() => changeConfirmation(null)}
        />
      </div>
    </>
  );
}

function ConnectionInspector({ token, connection, quotes, probe, priceDraft, fxDrafts, credential, busy, setProbe, setPrice, setFx, setCredential, action, requestConfirmation, addManualPrice, onDeleted }: {
  token: string;
  connection: ProviderConnection;
  quotes: ModelPriceQuote[];
  probe: ProbeDraft;
  priceDraft: PriceDraft;
  fxDrafts: Record<string, string>;
  credential: string;
  busy: boolean;
  setProbe: (value: ProbeDraft) => void;
  setPrice: (value: PriceDraft) => void;
  setFx: (id: string, value: string) => void;
  setCredential: (value: string) => void;
  action: RunAction;
  requestConfirmation: (request: ConfirmationRequest) => void;
  addManualPrice: () => void;
  onDeleted: () => void;
}) {
  const [catalogOpen, setCatalogOpen] = useState(false);
  const [catalogSearch, setCatalogSearch] = useState("");
  const discoveredModels = connection.discovered_models ?? [];
  const verifiedModels = connection.verified_models ?? [];
  const verifiedSet = new Set(verifiedModels);
  const filteredCatalog = catalogSearch.trim()
    ? discoveredModels.filter((model) =>
        model.toLowerCase().includes(catalogSearch.trim().toLowerCase()),
      )
    : discoveredModels;

  function refreshModels() {
    return action(() => testProviderConnection(token, connection.id), (result) => (
      discoveryFailed(result.model_discovery_status)
        ? { error: result.model_discovery_message || result.message }
        : result.message
    ));
  }

  function verifyModel() {
    return action(
      () => testProviderConnection(token, connection.id, {
        mode: "live",
        capability: probe.capability,
        model: probe.model.trim(),
        embedding_dim: probe.capability === "embedding" && probe.embeddingDim ? Number(probe.embeddingDim) : undefined,
      }),
      (result) => result.status === "ready" ? result.message : { error: result.message },
    );
  }

  function saveCredential() {
    return action(async () => {
      const updated = await replaceProviderCredential(token, connection.id, credential);
      setCredential("");
      return updated;
    }, (result) => discoveryFeedback(result, "API Key 已保存"));
  }

  return (
    <div className="space-y-5 border-t border-slate-200 p-4 sm:p-5">
      <section aria-labelledby="connection-health-heading">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 id="connection-health-heading" className="text-sm font-semibold text-slate-950">连接状态</h3>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <StatusBadge variant={providerStatusVariant(connection.status)}>{providerStatusLabels[connection.status]}</StatusBadge>
              <StatusBadge variant={connection.model_discovery_status === "ready" ? "success" : connection.model_discovery_status === "unsupported" ? "neutral" : "warning"}>
                模型目录：{connection.model_discovery_status === "ready" ? "已刷新" : connection.model_discovery_status === "unsupported" ? "不支持" : "需检查"}
              </StatusBadge>
            </div>
          </div>
          <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void refreshModels()}>刷新模型列表</Button>
        </div>
        <p className="mt-3 text-sm text-slate-700 [overflow-wrap:anywhere]">{connection.last_test_message ?? "尚未检测连接。"}</p>
        <div className="mt-3 space-y-3 border-y border-slate-200 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-3 text-xs">
              <span className="font-medium text-slate-700">供应商目录 · {discoveredModels.length}</span>
              <span className="text-slate-300">|</span>
              <span className="font-medium text-slate-700">真实验证 · {verifiedModels.length}</span>
            </div>
            {discoveredModels.length > 0 ? (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => setCatalogOpen((prev) => !prev)}
                aria-expanded={catalogOpen}
              >
                {catalogOpen ? "收起模型列表" : `下拉查看全部 (${discoveredModels.length})`}
              </Button>
            ) : null}
          </div>

          {discoveredModels.length === 0 ? (
            <p className="text-xs text-slate-600 [overflow-wrap:anywhere]">
              {connection.model_discovery_message || "尚未发现模型，请点击「刷新模型列表」。"}
            </p>
          ) : catalogOpen ? (
            <div className="space-y-2 rounded-lg border border-slate-200 bg-slate-50/70 p-2.5">
              <Input
                label="筛选已获取模型"
                value={catalogSearch}
                onChange={(event) => setCatalogSearch(event.target.value)}
                placeholder="输入模型名称关键词筛选…"
                autoComplete="off"
                spellCheck={false}
              />
              <div className="app-scroller max-h-52 space-y-1 overflow-y-auto rounded-md border border-slate-200 bg-white p-1">
                {filteredCatalog.length ? (
                  filteredCatalog.map((model) => (
                    <button
                      key={model}
                      type="button"
                      disabled={connection.is_read_only}
                      onClick={() => setProbe({ ...probe, model })}
                      className={`flex w-full items-center justify-between gap-2 rounded px-2.5 py-1.5 text-left text-xs transition-colors hover:bg-brand-50 disabled:cursor-default disabled:hover:bg-transparent ${
                        probe.model === model ? "bg-brand-50/80 text-brand-900" : "text-slate-800"
                      }`}
                    >
                      <span className="min-w-0 truncate font-mono">{model}</span>
                      <span className="flex shrink-0 items-center gap-1.5">
                        {verifiedSet.has(model) ? (
                          <span className="rounded bg-emerald-50 px-1.5 py-0.5 text-[11px] text-emerald-700">已验证</span>
                        ) : null}
                        {!connection.is_read_only ? (
                          <span className="text-[11px] text-slate-500">填入验证</span>
                        ) : null}
                      </span>
                    </button>
                  ))
                ) : (
                  <p className="px-2.5 py-2 text-xs text-slate-500">没有匹配的模型。</p>
                )}
              </div>
            </div>
          ) : (
            <div className="flex flex-wrap gap-1.5">
              {discoveredModels.slice(0, 6).map((model) => (
                <button
                  key={model}
                  type="button"
                  disabled={connection.is_read_only}
                  onClick={() => setProbe({ ...probe, model })}
                  className="inline-flex max-w-full items-center gap-1 rounded border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-xs text-slate-700 transition-colors hover:border-brand-300 hover:bg-brand-50 hover:text-brand-900 disabled:cursor-default"
                  title="点击填入下方真实验证模型"
                >
                  <span className="truncate">{model}</span>
                  {verifiedSet.has(model) ? <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-emerald-500" /> : null}
                </button>
              ))}
              {discoveredModels.length > 6 ? (
                <button
                  type="button"
                  onClick={() => setCatalogOpen(true)}
                  className="rounded border border-dashed border-slate-300 px-2 py-0.5 text-xs font-medium text-brand-700 hover:border-brand-400 hover:bg-brand-50/60"
                >
                  +{discoveredModels.length - 6} 更多…
                </button>
              ) : null}
            </div>
          )}

          {verifiedModels.length > 0 ? (
            <p className="text-xs text-slate-600 [overflow-wrap:anywhere]">
              已真实验证：{verifiedModels.join("、")}
            </p>
          ) : null}
        </div>
      </section>

      {!connection.is_read_only ? (
        <section aria-labelledby="credential-heading" className="space-y-3">
          <h3 id="credential-heading" className="text-sm font-semibold text-slate-950">凭据</h3>
          <Input
            label={connection.api_key_configured ? `替换 API Key（当前末四位 ${connection.api_key_hint ?? "未知"}）` : "设置 API Key"}
            type="password"
            autoComplete="new-password"
            spellCheck={false}
            value={credential}
            onChange={(event) => setCredential(event.target.value)}
            placeholder="已保存密钥不会回显"
          />
          <div className="flex flex-wrap gap-2">
            <Button type="button" size="sm" disabled={!credential.trim() || busy} onClick={() => void saveCredential()}>保存 API Key</Button>
            {connection.api_key_configured ? <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => requestConfirmation({ title: "删除 API Key", description: `将删除连接“${connection.name}”保存的 API Key，连接会立即失去鉴权能力。`, confirmLabel: "确认删除密钥", run: () => clearProviderCredential(token, connection.id), success: "API Key 已删除。" })}>删除密钥</Button> : null}
            <Button type="button" size="sm" variant="danger" disabled={busy} onClick={() => requestConfirmation({ title: "删除模型连接", description: "删除后无法恢复；仍被工作区或平台设置引用的连接会被服务器拒绝删除。", confirmLabel: "确认删除连接", requiredText: connection.name, run: () => deleteProviderConnection(token, connection.id), success: "连接已删除。", afterSuccess: onDeleted })}>删除连接</Button>
          </div>
        </section>
      ) : null}

      <section aria-labelledby="probe-heading" className="border-t border-slate-200 pt-5">
        <h3 id="probe-heading" className="text-sm font-semibold text-slate-950">真实验证</h3>
        <div className="mt-3 grid gap-3 sm:grid-cols-2">
          <Select label="验证能力" value={probe.capability} disabled={connection.is_read_only} onChange={(event) => setProbe({ ...probe, capability: event.target.value as ProbeDraft["capability"] })}>{connection.capabilities.map((capability) => <option key={capability} value={capability}>{providerCapabilityLabels[capability]}</option>)}</Select>
          <ModelCombobox
            label="验证模型"
            connection={connection}
            value={probe.model}
            disabled={connection.is_read_only}
            onChange={(model) => setProbe({ ...probe, model })}
            placeholder="下拉选择或输入模型 ID"
            helperText={connection.available_models.length ? `可从 ${connection.available_models.length} 个已获取模型下拉选择` : "可手动输入模型 ID"}
          />
          <Input label="向量维度（Embedding）" tooltip="向量模型输出的数组长度（本项目数据库默认 1024 维），留空时按模型默认维度验证。" type="number" min={1} value={probe.embeddingDim} disabled={connection.is_read_only || probe.capability !== "embedding"} onChange={(event) => setProbe({ ...probe, embeddingDim: event.target.value })} />
          <div className="flex items-end"><Button type="button" size="sm" variant="secondary" disabled={connection.is_read_only || busy || !probe.model.trim()} onClick={() => void verifyModel()}>真实验证（可能计费）</Button></div>
        </div>
      </section>

      <Disclosure
        variant="subtle"
        title="价格与预算依据"
        meta={`${quotes.filter((quote) => quote.status === "approved").length} 个已批准`}
        bodyClassName="space-y-4"
      >
        {quotes.length ? quotes.map((quote) => {
          const billingLabel = quote.billing_mode === "per_token" ? "按 Token" : quote.billing_mode === "per_request" ? "按次" : quote.billing_mode === "subscription" ? "订阅影子价" : quote.billing_mode;
          const quoteStatusLabel = quote.status === "approved" ? "已批准" : quote.status === "candidate" ? "待审批" : quote.status === "rejected" ? "已拒绝" : quote.status;
          const sourceLabel = quote.source_type === "catalog" ? "公开目录" : quote.source_type === "manual" ? "手工录入" : quote.source_type;
          const capLabel = providerCapabilityLabels[quote.capability as keyof typeof providerCapabilityLabels] ?? quote.capability;
          return (
            <div key={quote.id} className="border-b border-slate-200 pb-4 text-xs text-slate-700 last:border-b-0 last:pb-0">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <span className="min-w-0 font-mono [overflow-wrap:anywhere]">{quote.model} <span className="font-sans text-slate-500">· {capLabel} · {billingLabel}</span></span>
                <span className="flex gap-1.5">
                  <StatusBadge variant={quote.status === "approved" ? "success" : quote.status === "candidate" ? "info" : "neutral"} dot={quote.status === "candidate"}>{quoteStatusLabel}</StatusBadge>
                  {quote.stale ? <StatusBadge variant="warning">待复核</StatusBadge> : null}
                </span>
              </div>
              <p className="mt-2">来源：{sourceLabel} · {quote.source_currency} · 输入 {quote.source_input_price ?? "-"} / 输出 {quote.source_output_price ?? "-"} / 请求 {quote.source_request_price ?? "-"}{quote.source_cache_read_price != null || quote.source_cache_write_price != null ? ` / 缓存命中 ${quote.source_cache_read_price ?? "按输入价"} / 缓存写入 ${quote.source_cache_write_price ?? "按输入价"}` : ""}</p>
              {quote.status === "candidate" && !connection.is_read_only ? <div className="mt-3 flex flex-wrap items-end gap-2"><Input label="非 USD 汇率" type="number" min={0} value={fxDrafts[quote.id] ?? ""} disabled={quote.source_currency === "USD"} onChange={(event) => setFx(quote.id, event.target.value)} /><Button type="button" size="sm" disabled={busy || (quote.source_currency !== "USD" && !fxDrafts[quote.id])} onClick={() => void action(() => approveModelPrice(token, quote.id, quote.source_currency === "USD" ? null : Number(fxDrafts[quote.id])), "价格已批准并成为预算依据。", "prices")}>批准</Button><Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void action(() => rejectModelPrice(token, quote.id), "价格候选已拒绝。", "prices")}>拒绝</Button></div> : null}
            </div>
          );
        }) : <p className="text-xs text-slate-600">尚无价格候选。公开目录未覆盖时可录入官方价格。</p>}

        {!connection.is_read_only ? <div className="grid gap-3 border-t border-slate-200 pt-4 sm:grid-cols-2"><ModelCombobox label="模型" connection={connection} value={priceDraft.model} onChange={(model) => setPrice({ ...priceDraft, model })} helperText="" /><Select label="能力" value={priceDraft.capability} onChange={(event) => setPrice({ ...priceDraft, capability: event.target.value as PriceDraft["capability"] })}>{connection.capabilities.map((capability) => <option key={capability} value={capability}>{providerCapabilityLabels[capability]}</option>)}</Select><Select label="计费模式" value={priceDraft.billingMode} onChange={(event) => setPrice({ ...priceDraft, billingMode: event.target.value as PriceDraft["billingMode"] })}><option value="per_token">按 Token</option><option value="per_request">按请求</option><option value="subscription">订阅影子价</option></Select><Input label="币种" value={priceDraft.currency} maxLength={3} onChange={(event) => setPrice({ ...priceDraft, currency: event.target.value })} />{priceDraft.billingMode === "per_token" ? <><Input label="输入 / 1M" type="number" min={0} value={priceDraft.input} onChange={(event) => setPrice({ ...priceDraft, input: event.target.value })} /><Input label="输出 / 1M" type="number" min={0} value={priceDraft.output} onChange={(event) => setPrice({ ...priceDraft, output: event.target.value })} /><Input label="缓存命中 / 1M（可空，按输入价）" type="number" min={0} value={priceDraft.cacheRead} onChange={(event) => setPrice({ ...priceDraft, cacheRead: event.target.value })} /><Input label="缓存写入 / 1M（可空，按输入价）" type="number" min={0} value={priceDraft.cacheWrite} onChange={(event) => setPrice({ ...priceDraft, cacheWrite: event.target.value })} /></> : <Input label="请求影子价" type="number" min={0} value={priceDraft.request} onChange={(event) => setPrice({ ...priceDraft, request: event.target.value })} />}<Input containerClassName="sm:col-span-2" label="价格来源" value={priceDraft.sourceRef} onChange={(event) => setPrice({ ...priceDraft, sourceRef: event.target.value })} /><Button type="button" size="sm" disabled={busy || !priceDraft.model.trim() || (priceDraft.billingMode === "per_token" ? !priceDraft.input : !priceDraft.request)} onClick={addManualPrice}>创建手工候选</Button></div> : null}
      </Disclosure>
    </div>
  );
}
