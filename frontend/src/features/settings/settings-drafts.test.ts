import { describe, expect, it } from "vitest";
import type { AppSettings, WorkspaceAiPolicy } from "@/lib/api/types";
import {
  createPolicyUpdate,
  createSettingsUpdate,
  isDirty,
  policyError,
} from "./settings-drafts";

const policy: WorkspaceAiPolicy = {
  workspace_id: "workspace",
  daily_budget: 10,
  soft_threshold_percent: 80,
  hard_threshold_percent: 120,
  primary_provider: "openai",
  primary_model: "primary",
  fallback_provider: "openai",
  fallback_model: "fallback",
  primary_connection_id: "primary-id",
  fallback_connection_id: "fallback-id",
  max_prompt_tokens: 6000,
  max_output_tokens: 4096,
  override_until: null,
  override_reason: null,
};

describe("settings drafts", () => {
  it("validates workspace budget thresholds through the public helper", () => {
    expect(policyError({ ...policy, hard_threshold_percent: 80 })).toContain("高于");
    expect(policyError({ ...policy, hard_threshold_percent: 350 })).toContain("101% 到 300%");
    expect(policyError({ ...policy, max_prompt_tokens: 512 })).toContain("1024 到 32000");
    expect(policyError({ ...policy, max_prompt_tokens: 64000 })).toContain("1024 到 32000");
    expect(policyError({ ...policy, primary_connection_id: null })).toContain("日常连接");
    expect(policyError(policy)).toBe("");
  });

  it("allows saving a fresh workspace policy without provider configuration", () => {
    expect(
      policyError({
        ...policy,
        daily_budget: 0,
        primary_connection_id: null,
        primary_model: "",
        fallback_connection_id: null,
        fallback_model: "",
      }),
    ).toBe("");
  });

  it("requires the model whenever a connection is selected", () => {
    expect(
      policyError({ ...policy, daily_budget: 0, primary_model: "" }),
    ).toContain("日常模型");
    expect(
      policyError({ ...policy, daily_budget: 0, fallback_model: "" }),
    ).toContain("备用模型");
  });

  it("requires primary and fallback routes once a budget is enabled", () => {
    expect(
      policyError({ ...policy, primary_connection_id: null, primary_model: "" }),
    ).toContain("日常连接");
    expect(
      policyError({ ...policy, fallback_connection_id: null, fallback_model: "" }),
    ).toContain("备用连接");
  });

  it("detects dirty drafts without treating missing data as changed", () => {
    expect(isDirty(policy, { ...policy })).toBe(false);
    expect(isDirty(policy, { ...policy, max_output_tokens: 8192 })).toBe(true);
    expect(isDirty(null, policy)).toBe(false);
  });

  it("omits read-only runtime fields from the update payload", () => {
    const settings = {
      llm_provider: "openai",
      llm_api_key_set: true,
      budget_date: "2026-07-15",
      daily_model_cost_spent: 1,
      daily_model_cost_reserved: 2,
      daily_model_cost_remaining: 3,
      embedding_dim: 1536,
    } as AppSettings;
    const update = createSettingsUpdate(settings);
    expect(update).not.toHaveProperty("llm_api_key_set");
    expect(update).not.toHaveProperty("budget_date");
    expect(update).not.toHaveProperty("embedding_dim");
  });

  it("persists only editable workspace policy fields", () => {
    const update = createPolicyUpdate(policy);
    expect(update).not.toHaveProperty("workspace_id");
    expect(update).not.toHaveProperty("primary_provider");
    expect(update).not.toHaveProperty("override_reason");
    expect(update).toHaveProperty("primary_connection_id", "primary-id");
  });
});
