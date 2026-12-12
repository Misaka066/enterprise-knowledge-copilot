vi.mock("@/components/kb-workspace-context", () => ({
  useKbWorkspace: () => ({ knowledgeBase: { current_user_permission: "owner" } }),
}));
vi.mock("next/navigation", () => ({ useParams: () => ({ id: "kb-1" }) }));
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { IngestJob } from "@/lib/api/types";
import { isActiveJobStatus, mergeJobsPreservingOrder } from "@/lib/job-state";
import JobsPage from "./page";

const api = vi.hoisted(() => ({
  cancelJob: vi.fn(),
  listJobs: vi.fn(),
}));

vi.mock("@/lib/api/domains/documents", () => api);
vi.mock("@/lib/api/transport", () => ({ getStoredToken: () => "cookie-session" }));

function job(overrides: Partial<IngestJob> = {}): IngestJob {
  return {
    id: "job-1",
    document_id: "document-1",
    document_version_id: "version-1",
    knowledge_base_id: null,
    type: "ingest",
    status: "running",
    progress: 42,
    progress_seq: 4,
    heartbeat_at: "2026-07-23T08:00:00Z",
    retryable: false,
    error: null,
    attempts: 1,
    created_at: "2026-07-23T07:59:00Z",
    ...overrides,
  };
}

describe("JobsPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listJobs.mockResolvedValue([job()]);
    api.cancelJob.mockResolvedValue(job({
      status: "cancel_requested",
      progress_seq: 5,
      heartbeat_at: "2026-07-23T08:01:00Z",
    }));
  });

  it("keeps cancellation-requested jobs in the polling set", () => {
    expect(isActiveJobStatus("pending")).toBe(true);
    expect(isActiveJobStatus("running")).toBe(true);
    expect(isActiveJobStatus("cancel_requested")).toBe(true);
    expect(isActiveJobStatus("cancelled")).toBe(false);
  });

  it("does not regress progress when an older poll response arrives", () => {
    const current = job({ progress: 60, progress_seq: 6 });
    const stale = job({ progress: 20, progress_seq: 5 });

    expect(mergeJobsPreservingOrder([current], [stale])).toEqual([current]);
  });

  it("requests cancellation and renders persisted liveness state", async () => {
    render(<JobsPage />);

    expect(await screen.findByText("42%")).toBeInTheDocument();
    expect(screen.getByText("进度序号 4")).toBeInTheDocument();
    expect(screen.getByText(/心跳/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "取消" }));

    await waitFor(() => expect(api.cancelJob).toHaveBeenCalledWith("cookie-session", "job-1"));
    expect(await screen.findByText("正在停止任务")).toBeInTheDocument();
    expect(screen.getByText("进度序号 5")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "取消" })).not.toBeInTheDocument();
  });
});
