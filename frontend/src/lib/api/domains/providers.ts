import type { ModelPriceQuote, ProviderConnection, ProviderConnectionDraft } from "../types";
import { apiDelete, apiDeleteJson, apiGet, apiPost, apiPut } from "../transport";

export const listProviderConnections = (token: string) =>
  apiGet<ProviderConnection[]>("/provider-connections", token);

export const createProviderConnection = (token: string, payload: ProviderConnectionDraft) =>
  apiPost<ProviderConnection>("/provider-connections", payload, token);

export const updateProviderConnection = (
  token: string,
  id: string,
  payload: Partial<
    Pick<ProviderConnection, "name" | "base_url" | "capabilities" | "catalog_provider_id">
  >,
) => apiPut<ProviderConnection>(`/provider-connections/${id}`, payload, token);

export const replaceProviderCredential = (token: string, id: string, apiKey: string) =>
  apiPost<ProviderConnection>(
    `/provider-connections/${id}/credentials`,
    { api_key: apiKey },
    token,
  );

export const clearProviderCredential = (token: string, id: string) =>
  apiDeleteJson<ProviderConnection>(`/provider-connections/${id}/credentials`, token);

export const testProviderConnection = (
  token: string,
  id: string,
  payload: {
    mode?: "metadata" | "live";
    capability?: ProviderConnection["capabilities"][number];
    model?: string;
    embedding_dim?: number;
  } = {},
) =>
  apiPost<{
    status: ProviderConnection["status"];
    message: string;
    capabilities: ProviderConnection["capabilities"];
    available_models: string[];
    discovered_models: string[];
    verified_models: string[];
    model_discovery_status: ProviderConnection["model_discovery_status"];
    model_discovery_message: string | null;
    models_refreshed_at: string | null;
    checked_at: string;
  }>(`/provider-connections/${id}/test`, payload, token);

export const deleteProviderConnection = (token: string, id: string) =>
  apiDelete(`/provider-connections/${id}`, token);

export const listModelPrices = (token: string) =>
  apiGet<ModelPriceQuote[]>("/model-prices", token);

export const syncModelPrices = (token: string) =>
  apiPost<{
    source: string;
    checked_connections: number;
    created_candidates: number;
    unchanged_candidates: number;
  }>("/model-prices/sync", {}, token);

export const createManualModelPrice = (
  token: string,
  payload: {
    provider_connection_id: string;
    model: string;
    capability: ProviderConnection["capabilities"][number];
    billing_mode: ModelPriceQuote["billing_mode"];
    source_currency: string;
    source_input_price?: number | null;
    source_output_price?: number | null;
    source_request_price?: number | null;
    source_cache_read_price?: number | null;
    source_cache_write_price?: number | null;
    source_ref: string;
    cost_basis: "provider_price" | "shadow_price";
  },
) => apiPost<ModelPriceQuote>("/model-prices/manual", payload, token);

export const approveModelPrice = (token: string, id: string, fxRate?: number | null) =>
  apiPost<ModelPriceQuote>(
    `/model-prices/${id}/approve`,
    { fx_rate_to_usd: fxRate ?? null },
    token,
  );

export const rejectModelPrice = (token: string, id: string) =>
  apiPost<ModelPriceQuote>(`/model-prices/${id}/reject`, {}, token);
