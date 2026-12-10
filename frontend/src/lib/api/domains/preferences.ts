import type { UserPreferences } from "../types";
import { apiGet, apiPut } from "../transport";

export const getUserPreferences = (token: string) =>
  apiGet<UserPreferences>("/users/me/preferences", token);

export const updateUserPreferences = (
  token: string,
  payload: Pick<UserPreferences, "always_show_handling">,
) => apiPut<UserPreferences>("/users/me/preferences", payload, token);
