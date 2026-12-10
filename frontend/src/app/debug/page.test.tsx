import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  listKnowledgeBases: vi.fn(),
  debugRetrieval: vi.fn(),
}));

vi.mock("@/lib/api/domains/eval", () => ({ debugRetrieval: api.debugRetrieval }));
vi.mock("@/lib/api/domains/knowledge-bases", () => ({ listKnowledgeBases: api.listKnowledgeBases }));
vi.mock("@/components/app-session-provider", () => ({
  useAppSession: () => ({ token: "token", currentWorkspaceId: "workspace-1" }),
}));

import DebugPage from "./page";

function candidate(snippet: string) {
  return {
    chunk_id: snippet,
    document_id: "document-1",
    document_version_id: "version-1",
    knowledge_base_id: "kb-1",
    seq: 1,
    score: 0.9,
    rerank_score: 0.9,
    vector_score: 0.9,
    keyword_score: 0.9,
    fusion_score: 0.9,
    heading_path: "VPN",
    page_from: 1,
    page_to: 1,
    snippet,
    block_type: "text",
    asset_id: null,
    source_ref: "doc.md",
    parser_name: "markdown",
    parse_confidence: 1,
    bbox: null,
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((nextResolve) => { resolve = nextResolve; });
  return { promise, resolve };
}

describe("DebugPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.listKnowledgeBases.mockResolvedValue([{ id: "kb-1", name: "IT", workspace_name: "Demo" }]);
  });

  it("keeps a newer retrieval result when an older response arrives late", async () => {
    const oldResult = deferred<ReturnType<typeof candidate>[]>();
    const nextResult = deferred<ReturnType<typeof candidate>[]>();
    api.debugRetrieval.mockImplementation((_token: string, _kbId: string, payload: { query: string }) => (
      payload.query === "旧问题" ? oldResult.promise : nextResult.promise
    ));
    render(<DebugPage />);
    await screen.findByRole("combobox", { name: "目标知识库" });
    const input = screen.getByLabelText("检索问题");
    fireEvent.change(input, { target: { value: "旧问题" } });
    fireEvent.click(screen.getByRole("button", { name: "运行检索" }));
    fireEvent.change(input, { target: { value: "新问题" } });
    fireEvent.click(screen.getByRole("button", { name: "运行检索" }));

    nextResult.resolve([candidate("新结果")]);
    expect(await screen.findByText("新结果")).toBeInTheDocument();
    oldResult.resolve([candidate("旧结果")]);
    await waitFor(() => expect(screen.queryByText("旧结果")).not.toBeInTheDocument());
    expect(screen.getByText("新结果")).toBeInTheDocument();
  });
});
