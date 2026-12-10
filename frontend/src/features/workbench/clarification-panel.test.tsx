import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ClarificationPanel, normaliseTicketKey } from "./clarification-panel";

function renderPanel(clarification: Parameters<typeof ClarificationPanel>[0]["clarification"]) {
  const handlers = {
    onRouteOption: vi.fn(),
    onTicketKey: vi.fn(),
    onScope: vi.fn(),
    onFallback: vi.fn(),
    onDismiss: vi.fn(),
  };
  render(<ClarificationPanel clarification={clarification} busy={false} {...handlers} />);
  return handlers;
}

describe("ClarificationPanel", () => {
  it("normalises ticket keys like the backend", () => {
    expect(normaliseTicketKey(" it-101 ")).toBe("IT-101");
    expect(normaliseTicketKey("IT-101; drop")).toBeNull();
    expect(normaliseTicketKey("工单")).toBeNull();
  });

  it("asks for the ticket number when the target is missing", () => {
    const handlers = renderPanel({
      kind: "route", input: "把它关闭", localMessageId: "m", message: "要处理哪一张工单？",
      options: [{ handling: "answer", label: "只查资料" }], routeKind: "missing_target", needsTicketKey: true,
    });
    const field = screen.getByLabelText("工单号");
    fireEvent.change(field, { target: { value: "bad key" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(screen.getByRole("alert")).toHaveTextContent("格式不正确");
    expect(handlers.onTicketKey).not.toHaveBeenCalled();
    fireEvent.change(field, { target: { value: "it-101" } });
    fireEvent.click(screen.getByRole("button", { name: "继续" }));
    expect(handlers.onTicketKey).toHaveBeenCalledWith("IT-101");
  });

  it("offers the proposed options and a cancel on every kind", () => {
    const option = { handling: "task" as const, label: "查看 IT-101 进度", input: "查看工单 IT-101 的进度" };
    const handlers = renderPanel({
      kind: "route", input: "那帮我处理一下", localMessageId: "m", message: "你想对工单 IT-101 做什么？",
      options: [option, { handling: "answer", label: "只查资料" }], routeKind: "missing_action", ticketKey: "IT-101",
    });
    expect(screen.queryByLabelText("工单号")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "查看 IT-101 进度" }));
    expect(handlers.onRouteOption).toHaveBeenCalledWith(option);
    fireEvent.click(screen.getByRole("button", { name: "取消" }));
    expect(handlers.onDismiss).toHaveBeenCalled();
  });

  it("keeps the fallback and scope choices", () => {
    const fallback = renderPanel({ kind: "fallback", input: "q", localMessageId: "m", message: "无写权限", code: "x" });
    fireEvent.click(screen.getByRole("button", { name: "改为查资料" }));
    expect(fallback.onFallback).toHaveBeenCalled();
  });
});
