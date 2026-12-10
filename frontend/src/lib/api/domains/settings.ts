import type { AppSettings, AppSettingsUpdate } from "../types";
import { apiGet, apiPut } from "../transport";

export async function getSettings(token: string): Promise<AppSettings> {
  return apiGet<AppSettings>("/admin/settings", token);
}

export async function updateSettings(
  token: string,
  payload: AppSettingsUpdate,
): Promise<AppSettings> {
  return apiPut<AppSettings>("/admin/settings", payload, token);
}
