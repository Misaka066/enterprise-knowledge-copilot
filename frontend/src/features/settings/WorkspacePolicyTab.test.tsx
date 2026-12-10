import { fireEvent, render, screen } from "@testing-library/react";
import type { ComponentProps } from "react";
import { describe, expect, it, vi } from "vitest";
import type { WorkspaceAiPolicy } from "@/lib/api/types";
import { WorkspacePolicyTab } from "./WorkspacePolicyTab";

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

function renderPolicy(overrides: Partial<ComponentProps<typeof WorkspacePolicyTab>> = {}) {
  return render(
    <WorkspacePolicyTab
      policy={policy}
      connections={[]}
      canEdit
      isPlatformAdmin
      validationError=""
      update={vi.fn()}
      {...overrides}
    />,
  );
}

describe("WorkspacePolicyTab", () => {
  it("changes the selected output preset", () => {
    const update = vi.fn();
    renderPolicy({ update });

    fireEvent.click(screen.getByRole("button", { name: /高质量/ }));

    expect(update).toHaveBeenCalledWith("max_output_tokens", 8192);
  });

  it("shows validation feedback beside the fields it affects", () => {
    renderPolicy({ validationError: "暂停阈值必须高于节省阈值" });

    expect(screen.getByText("暂停阈值必须高于节省阈值")).toBeInTheDocument();
  });
});
