import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { OverlayProvider } from "@/components/ui/dropdown-menu";
import { AssistantMessage, feedbackModeForMessage } from "./assistant-message";
import type { Message } from "@/lib/api/types";

vi.mock("next/navigation", () => ({ usePathname: () => "/" }));

const citation = {
  chunk_id: "chunk-1",
  source_available: true,
  chunk_seq: 1,
  document_id: "document-1",
  filename: "VPN 手册.pdf",
  version_no: 1,
  source_ref: "第 4 节",
  score: 0.92,
  rerank_score: 0.9,
  snippet: "高优先级 VPN 故障在 15 分钟内响应。",
  page: 4,
  heading_path: "服务级别",
  knowledge_base_id: "kb-1",
  knowledge_base_name: "VPN 知识库",
};

const message: Message = {
  id: "message-1",
  conversation_id: "conversation-1",
  role: "assistant",
  message_kind: "chat",
  agent_run_id: null,
  content: "高优先级 VPN 故障会在 **15 分钟内响应**。[1]\n可使用 `vpnctl status` 检查客户端。",
  token_in: 0,
  token_out: 0,
  cost: 0,
  latency_ms: 0,
  confidence: null,
  created_at: "2026-07-22T00:00:00Z",
  citations: [citation],
};

describe("AssistantMessage", () => {
  it("never guesses missing citation numbers or an unverified historical order", () => {
    const onCitation = vi.fn();
    const second = { ...citation, citation_index: 2 };
    const { rerender } = render(<AssistantMessage message={{ ...message, content: "规则 [1]，例外 [2]", citations: [second] }} onCitation={onCitation}/>);
    expect(screen.queryByRole("button", { name: "查看引用 1" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "查看引用 2" }));
    expect(onCitation.mock.calls[0][0]).toEqual(second);
    rerender(<AssistantMessage message={{ ...message, citations: [{ ...citation, order_verified: false }] }} onCitation={onCitation}/>);
    expect(screen.queryByRole("button", { name: "查看引用 1" })).toBeNull();
    expect(screen.getByText(/历史引用顺序无法确认/)).toBeVisible();
  });
  it("preserves personal history quotes and links to the source conversation", () => {
    const source = "/?conversation=0134eb7b-8ba4-4be4-8d0b-4e8b26bee055";
    render(
      <AssistantMessage
        message={{
          ...message,
          content: `本人历史记录\n- Atlas **试点** [1] [资料](https://example.com) [查看原会话](${source})`,
          citations: [],
          verification_status: "unsupported",
          verification_reason: "personal_history_lookup",
        }}
        onCitation={vi.fn()}
      />,
    );
    expect(screen.getByText(/Atlas \*\*试点\*\* \[1\]/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看原会话" })).toHaveAttribute("href", source);
    expect(screen.getAllByRole("link")).toHaveLength(1);
  });

  it("shows the reporter only the case status and the handler's reply", () => {
    render(
      <AssistantMessage
        message={{
          ...message,
          content: "知识库暂未覆盖该问题。",
          citations: [],
          verification_status: "unsupported",
          verification_reason: "no_context",
          feedback_case: {
            id: "case-1",
            status: "resolved",
            user_visible_reply: "已补充《VPN 接入手册》第 3 节，重新提问即可。",
            replied_at: "2026-09-22T09:00:00Z",
            updated_at: "2026-09-22T09:00:00Z",
          },
        }}
        onCitation={vi.fn()}
      />,
    );

    expect(screen.getByRole("status", { name: "反馈处理状态：已解决" })).toHaveTextContent("反馈已解决");
    expect(screen.getByText(/维护人员回复：已补充《VPN 接入手册》第 3 节/)).toBeInTheDocument();
  });

  it("labels in-flight cases as being handled without exposing handler detail", () => {
    render(
      <AssistantMessage
        message={{
          ...message,
          content: "知识库暂未覆盖该问题。",
          citations: [],
          verification_status: "unsupported",
          verification_reason: "no_context",
          feedback_case: { id: "case-1", status: "regression_failed", user_visible_reply: "", replied_at: null, updated_at: "2026-09-22T09:00:00Z" },
        }}
        onCitation={vi.fn()}
      />,
    );

    expect(screen.getByRole("status", { name: "反馈处理状态：处理中" })).toBeInTheDocument();
    expect(screen.queryByText(/回归/)).not.toBeInTheDocument();
  });

  it("formats emphasis and inline code while keeping citations interactive", () => {
    const onCitation = vi.fn();
    render(<AssistantMessage message={message} onCitation={onCitation} />);

    expect(screen.getByText("15 分钟内响应").closest("strong")).not.toBeNull();
    expect(screen.getByText("vpnctl status").tagName).toBe("CODE");
    expect(screen.queryByText("**15 分钟内响应**")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "查看引用 1" }));
    expect(onCitation).toHaveBeenCalledWith(citation);
  });

  it("renders the actual Grok Markdown table with a clickable citation in every fact row", () => {
    // Actual M04 Grok output; the original raw response is retained separately.
    const actualGrokTable = `| 项目属性 | 结论及其必要依据 |
|----------|-------------------|
| 当前阶段 | Atlas 项目的当前阶段是试点阶段，其必要依据 [1]。 |
| 版本 | Atlas 项目的版本为 v2，其必要依据 [1]。 |
| 响应时限 | Atlas 项目的响应时限为 30 分钟，其必要依据 [1]。 |`;
    const atlasCitation = { ...citation, filename: "Atlas 项目制度.md", snippet: "Atlas 项目当前处于试点阶段，版本为 v2；响应时限为 30 分钟。" };
    const onCitation = vi.fn();
    render(<AssistantMessage message={{ ...message, content: actualGrokTable, citations: [atlasCitation] }} onCitation={onCitation} />);
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.getAllByRole("columnheader")).toHaveLength(2);
    expect(screen.getAllByRole("row")).toHaveLength(4);
    const buttons = screen.getAllByRole("button", { name: "查看引用 1" });
    expect(buttons).toHaveLength(3);
    for (const button of buttons) fireEvent.click(button);
    expect(onCitation).toHaveBeenCalledTimes(3);
    expect(onCitation).toHaveBeenLastCalledWith(atlasCitation);
    expect(screen.queryByText("|----------|-------------------|")).not.toBeInTheDocument();
  });

  it("preserves ordinary pipe text, malformed separators, and fenced code", () => {
    const content = "A | B\n说明 | 内容\n| not | a separator |\n\n```md\n| A | B |\n| --- | --- |\n| x | y |\n```";
    render(<AssistantMessage message={{ ...message, content, citations: [] }} onCitation={vi.fn()} />);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(screen.getByText("A | B").closest("p")).not.toBeNull();
    expect(screen.getByText(/\| x \| y \|/).closest("code")).not.toBeNull();
  });

  it.each([true, false])("reports a no-context refusal and shows whether a case opened (%s)", async (opened) => {
    const onFeedback = vi.fn(async () => opened);
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            content: "未在知识库中找到与问题相关的内容，无法基于知识库回答。",
            verification_status: "unsupported",
            verification_reason: "no_context",
          }}
          onCitation={vi.fn()}
          onFeedback={onFeedback}
        />
      </OverlayProvider>,
    );

    expect(screen.queryByRole("button", { name: "查看引用 1" })).not.toBeInTheDocument();
    expect(screen.queryByText("查看 1 个来源")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "有帮助" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "没解决" })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "报告未解决的问题" }));
    expect(screen.getByRole("menuitem", { name: "知识库里应该有相关资料" })).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "只回答了一部分" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "处理失败，仍需要这个答案" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("menuitem", { name: "知识库里应该有相关资料" }));

    await waitFor(() => expect(onFeedback).toHaveBeenCalledWith("message-1", {
      kind: "issue_report",
      reason: "wrong_refusal",
      comment: "知识库里应该有相关资料",
    }));
    expect(await screen.findByText(opened ? "已报告，维护人员会跟进" : "已记录本次体验反馈")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "报告未解决的问题" })).toBeDisabled();
  });

  it("offers only the system failure report for failed generations", () => {
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            citations: [],
            content: "本轮回答生成失败，请稍后重试。",
            verification_status: null,
            verification_reason: "generation_failed",
          }}
          onCitation={vi.fn()}
          onFeedback={vi.fn(async () => undefined)}
        />
      </OverlayProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "报告未解决的问题" }));
    expect(screen.getByRole("menuitem", { name: "处理失败，仍需要这个答案" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "知识库里应该有相关资料" })).not.toBeInTheDocument();
  });

  it("treats an evidence budget that fits no chunk as a system failure, not a knowledge gap", () => {
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            citations: [],
            content: "未在知识库中找到充分依据。",
            verification_status: "unsupported",
            verification_reason: "context_budget_exhausted",
          }}
          onCitation={vi.fn()}
          onFeedback={vi.fn(async () => undefined)}
        />
      </OverlayProvider>,
    );

    fireEvent.click(screen.getByRole("button", { name: "报告未解决的问题" }));
    expect(screen.getByRole("menuitem", { name: "处理失败，仍需要这个答案" })).toBeInTheDocument();
    expect(screen.queryByRole("menuitem", { name: "知识库里应该有相关资料" })).not.toBeInTheDocument();
  });

  it("keeps ratings for delivered answers and disables everything for cancelled turns", async () => {
    const onFeedback = vi.fn(async () => undefined);
    const { unmount } = render(
      <OverlayProvider>
        <AssistantMessage
          message={{ ...message, verification_status: "supported", verification_reason: "valid_citation" }}
          onCitation={vi.fn()}
          onFeedback={onFeedback}
        />
      </OverlayProvider>,
    );

    expect(screen.queryByRole("button", { name: "报告未解决的问题" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "没解决" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "答案不准确" }));
    await waitFor(() => expect(onFeedback).toHaveBeenCalledWith("message-1", { rating: "not_useful", comment: "答案不准确" }));
    unmount();

    render(
      <OverlayProvider>
        <AssistantMessage
          message={{ ...message, citations: [], content: "本轮生成已停止。", verification_status: null, verification_reason: "generation_cancelled" }}
          onCitation={vi.fn()}
          onFeedback={onFeedback}
        />
      </OverlayProvider>,
    );
    expect(screen.queryByRole("button", { name: "有帮助" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "报告未解决的问题" })).not.toBeInTheDocument();
  });

  it("classifies delivered partial answers as both rateable and reportable", () => {
    expect(feedbackModeForMessage({ content: "本轮已检索到候选资料，但尚未确认能支持回答的依据，暂时无法回答。请核对相关文档或补充问题条件。", verification_status: "partial", verification_reason: "coverage_incomplete" })).toBe("report");
    expect(feedbackModeForMessage({ verification_status: "partial", verification_reason: "coverage_incomplete" })).toBe("both");
    expect(feedbackModeForMessage({ verification_status: "partial", verification_reason: "llm_claims_partial:2/3" })).toBe("both");
    expect(feedbackModeForMessage({ verification_status: "unsupported", verification_reason: "missing_or_invalid_citation" })).toBe("report");
    expect(feedbackModeForMessage({ verification_status: null, verification_reason: "coverage_incomplete" })).toBe("report");
    expect(feedbackModeForMessage({ verification_status: "supported", verification_reason: "llm_claims_supported:3/3" })).toBe("rate");
    expect(feedbackModeForMessage({ verification_status: null, verification_reason: null })).toBe("rate");
    expect(feedbackModeForMessage({ verification_status: null, verification_reason: "generation_cancelled" })).toBe("none");
  });

  it("shows a partial answer with its citations, ratings and the report control", async () => {
    const onFeedback = vi.fn(async () => undefined);
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            content: "高优先级 VPN 故障会在 15 分钟内响应 [1]。\n\n以下问题未在知识库中找到充分依据：低优先级故障的响应时限",
            verification_status: "partial",
            verification_reason: "coverage_incomplete",
          }}
          onCitation={vi.fn()}
          onFeedback={onFeedback}
        />
      </OverlayProvider>,
    );

    expect(screen.getByRole("note")).toHaveTextContent("部分回答");
    expect(screen.getByRole("button", { name: "查看引用 1" })).toBeInTheDocument();
    expect(screen.getByText("查看 1 个来源")).toBeInTheDocument();
    expect(screen.getByText(/低优先级故障的响应时限/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "有帮助" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "报告未解决的问题" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "只回答了一部分" }));
    await waitFor(() => expect(onFeedback).toHaveBeenCalledWith("message-1", {
      kind: "issue_report",
      reason: "partial_answer",
      comment: "只回答了一部分",
    }));
  });

  it("words the verification note after what actually ran and flags changed sources", () => {
    const { rerender } = render(
      <OverlayProvider>
        <AssistantMessage
          message={{ ...message, verification_status: "supported", verification_reason: "valid_citation" }}
          onCitation={vi.fn()}
        />
      </OverlayProvider>,
    );
    expect(screen.getByLabelText("核验说明")).toHaveTextContent("未逐条核对");
    expect(screen.queryByText(/已更新、删除或不再适用/)).toBeNull();

    rerender(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            verification_status: "supported",
            verification_reason: "llm_claims_supported:1/1",
            verification_mode: "llm_batch",
            citations: [{ ...citation, version_status: "outdated", current_version_no: 2 }],
          }}
          onCitation={vi.fn()}
        />
      </OverlayProvider>,
    );
    expect(screen.getByLabelText("核验说明")).toHaveTextContent("模型已逐条核对");
    expect(screen.getByText(/已更新、删除或不再适用/)).toBeInTheDocument();
  });

  it("says when cited files look like unlinked versions of one matter", () => {
    const older = { ...citation, document_id: "doc-a", filename: "报销制度2025.pdf", possible_conflict_document_ids: ["doc-b"] };
    const newer = { ...citation, chunk_id: "chunk-2", document_id: "doc-b", filename: "报销制度2026.pdf", possible_conflict_document_ids: ["doc-a"] };
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{ ...message, content: "三十天[1]，或十五天[2]。", verification_status: "supported", verification_reason: "valid_citation", citations: [older, newer] }}
          onCitation={vi.fn()}
        />
      </OverlayProvider>,
    );
    const note = screen.getByLabelText("来源可能冲突");
    expect(note).toHaveTextContent("《报销制度2025.pdf》《报销制度2026.pdf》");
    expect(note).toHaveTextContent("设置替代关系");
  });

  it("renders Markdown headings, lists, blockquotes, links and highlights only the chosen feedback button", async () => {
    const onFeedback = vi.fn(async () => undefined);
    const onCitation = vi.fn();
    const secondCitation = { ...citation, id: "cit-2", chunk_id: "chunk-2", filename: "网络规范.md" };
    render(
      <OverlayProvider>
        <AssistantMessage
          message={{
            ...message,
            content: "### 办理步骤\n> 需先完成审批\n- 第一步打开 [指南](https://example.com/guide) [1]\n- 第二步提交工单 [2]",
            verification_status: "supported",
            citations: [citation, secondCitation],
          }}
          onCitation={onCitation}
          onFeedback={onFeedback}
        />
      </OverlayProvider>,
    );

    expect(screen.getByRole("heading", { name: "办理步骤" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "指南" })).toHaveAttribute("href", "https://example.com/guide");
    expect(screen.getAllByRole("listitem")).toHaveLength(2);

    fireEvent.click(screen.getByRole("button", { name: "查看 2 个来源" }));
    expect(onCitation).toHaveBeenCalledWith(citation, [citation, secondCitation]);

    fireEvent.click(screen.getByRole("button", { name: "网络规范.md" }));
    expect(onCitation).toHaveBeenLastCalledWith(secondCitation, [citation, secondCitation]);

    fireEvent.click(screen.getByRole("button", { name: "没解决" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "答案不准确" }));
    await waitFor(() => expect(onFeedback).toHaveBeenCalledWith("message-1", { rating: "not_useful", comment: "答案不准确" }));
    expect(screen.getByRole("button", { name: "有帮助" }).className).not.toContain("text-emerald-700");
    expect(screen.getByRole("button", { name: "没解决" }).className).toContain("text-amber-700");
  });

  it("preserves wildcard and arithmetic asterisks and formats bold inside links", () => {
    render(
      <AssistantMessage
        message={{
          ...message,
          content: "支持 *.pdf 和 *.docx，计算公式 2 * 3 * 4，详见 [**VPN 指南**](https://example.com/vpn) 与 *重点*。",
          citations: [],
        }}
        onCitation={vi.fn()}
      />,
    );
    expect(screen.getByText(/支持 \*\.pdf 和 \*\.docx，计算公式 2 \* 3 \* 4/)).toBeInTheDocument();
    const link = screen.getByRole("link", { name: "VPN 指南" });
    expect(link.querySelector("strong")).not.toBeNull();
    expect(screen.getByText("重点").closest("em")).not.toBeNull();
  });

  it("supports copying the full answer and fenced code blocks and highlights the active citation", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const codeMessage: Message = {
      ...message,
      content: "请执行以下命令排查 [1]：\n```bash\nvpnctl status\n```",
      verification_status: "supported",
      citations: [citation],
    };
    render(
      <OverlayProvider>
        <AssistantMessage
          message={codeMessage}
          activeCitation={citation}
          onCitation={vi.fn()}
        />
      </OverlayProvider>,
    );

    expect(screen.getByRole("button", { name: "查看引用 1" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "VPN 手册.pdf" })).toHaveAttribute("aria-current", "true");

    fireEvent.click(screen.getByRole("button", { name: "复制代码" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("vpnctl status\n"));
    expect(await screen.findByRole("button", { name: "已复制代码" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "复制回答" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(codeMessage.content));
    expect(await screen.findByRole("button", { name: "已复制回答" })).toBeInTheDocument();
  });
});
