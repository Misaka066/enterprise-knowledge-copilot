"use client";

import type { FallbackRoute, ProviderConnection } from "@/lib/api/types";
import { Button } from "@/components/ui/button";
import { HelpTip } from "@/components/ui/help-tip";
import { Select } from "@/components/ui/input";
import { ModelCombobox } from "./model-combobox";

const MAX_FALLBACK_ROUTES = 5;

type Props = {
  title: string;
  description: string;
  tooltip: string;
  capability: "llm" | "rerank";
  routes: FallbackRoute[];
  connections: ProviderConnection[];
  primaryConnectionId?: string | null;
  disabled?: boolean;
  onChange: (next: FallbackRoute[]) => void;
};

export function FallbackRoutesEditor({
  title,
  description,
  tooltip,
  capability,
  routes,
  connections,
  primaryConnectionId,
  disabled = false,
  onChange,
}: Props) {
  const capableConnections = connections.filter((item) => item.capabilities.includes(capability));
  const readyConnections = capableConnections.filter((item) => item.status === "ready");

  function addRoute() {
    if (routes.length >= MAX_FALLBACK_ROUTES) return;
    const usedIds = new Set([
      ...(primaryConnectionId ? [primaryConnectionId] : []),
      ...routes.map((item) => item.connection_id),
    ]);
    const preferred =
      readyConnections.find((item) => !usedIds.has(item.id)) ??
      readyConnections[0] ??
      capableConnections[0];
    const defaultConnectionId = preferred?.id ?? "";
    const defaultModel = preferred?.available_models[0] ?? "";
    onChange([...routes, { connection_id: defaultConnectionId, model: defaultModel }]);
  }

  function updateRoute(index: number, patch: Partial<FallbackRoute>) {
    onChange(routes.map((item, idx) => (idx === index ? { ...item, ...patch } : item)));
  }

  function moveRoute(index: number, direction: -1 | 1) {
    const target = index + direction;
    if (target < 0 || target >= routes.length) return;
    const next = [...routes];
    const [moved] = next.splice(index, 1);
    next.splice(target, 0, moved);
    onChange(next);
  }

  function removeRoute(index: number) {
    onChange(routes.filter((_, idx) => idx !== index));
  }

  return (
    <div className="space-y-3 rounded-lg border border-slate-200 bg-slate-50/50 p-4 md:col-span-2">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1">
            <h3 className="text-sm font-semibold text-slate-950">{title}</h3>
            <HelpTip label={title} content={tooltip} />
          </div>
          <p className="mt-0.5 text-xs leading-relaxed text-slate-600">{description}</p>
        </div>
        <Button
          type="button"
          size="sm"
          variant="secondary"
          disabled={disabled || routes.length >= MAX_FALLBACK_ROUTES || !capableConnections.length}
          onClick={addRoute}
        >
          添加备选 ({routes.length}/{MAX_FALLBACK_ROUTES})
        </Button>
      </div>

      {!capableConnections.length ? (
        <p className="text-xs text-slate-500">
          尚无支持该能力的模型连接，请先在「模型与连接」中创建并检测可用连接。
        </p>
      ) : routes.length === 0 ? (
        <p className="rounded-md border border-dashed border-slate-300 bg-white px-3 py-2.5 text-xs text-slate-600">
          尚未配置备选模型。添加后，当主供应商超时、限流、熔断、鉴权失效或返回异常时，系统将按顺位自动切换至备选供应商。
        </p>
      ) : (
        <ol className="space-y-3">
          {routes.map((route, index) => {
            const selectedConnection = capableConnections.find((item) => item.id === route.connection_id);
            const isNotReady = Boolean(selectedConnection && selectedConnection.status !== "ready");
            return (
              <li
                key={`${index}-${route.connection_id}`}
                className="rounded-lg border border-slate-200 bg-white p-3.5"
              >
                <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="inline-flex items-center rounded bg-brand-50 px-2 py-0.5 text-xs font-medium text-brand-700">
                      备选 {index + 1}
                    </span>
                    {isNotReady ? (
                      <span className="rounded bg-amber-50 px-2 py-0.5 text-xs text-amber-800">
                        连接尚未通过检测，请先在「模型与连接」测试
                      </span>
                    ) : null}
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={disabled || index === 0}
                      onClick={() => moveRoute(index, -1)}
                    >
                      上移
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={disabled || index === routes.length - 1}
                      onClick={() => moveRoute(index, 1)}
                    >
                      下移
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={disabled}
                      onClick={() => removeRoute(index)}
                      className="text-red-700 hover:bg-red-50 hover:text-red-800"
                    >
                      移除
                    </Button>
                  </div>
                </div>

                <div className="grid gap-3 md:grid-cols-2">
                  <Select
                    label={`备选 ${index + 1} 供应商连接`}
                    value={route.connection_id}
                    disabled={disabled}
                    onChange={(event) => {
                      const nextConnId = event.target.value;
                      const nextConn = capableConnections.find((item) => item.id === nextConnId);
                      updateRoute(index, {
                        connection_id: nextConnId,
                        model: nextConn?.available_models[0] ?? "",
                      });
                    }}
                  >
                    <option value="">请选择供应商连接</option>
                    {capableConnections.map((item) => (
                      <option key={item.id} value={item.id}>
                        {item.name}
                        {item.status !== "ready" ? "（未就绪）" : ""}
                      </option>
                    ))}
                  </Select>
                  <ModelCombobox
                    label={`备选 ${index + 1} 模型`}
                    connection={selectedConnection}
                    value={route.model}
                    disabled={disabled || !route.connection_id}
                    onChange={(model) => updateRoute(index, { model })}
                    placeholder={route.connection_id ? "下拉选择或手动填写模型 ID" : "请先选择供应商连接"}
                  />
                </div>
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}
