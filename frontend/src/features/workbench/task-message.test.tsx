import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { TaskMessage } from "./task-message";
import { agentRunErrorMessage } from "@/lib/agent-status";
import type { AgentRun, Message } from "@/lib/api/types";

describe("TaskMessage", () => {
  it("shows the latest agent step and opens its inspector", () => {
    const onOpen = vi.fn();
    const message = {
      id: "message-1",
      content: "创建 VPN 故障工单",
    } as Message;
    const run = {
      status: "running",
      simulated: true,
      execution_mode: "simulated",
      steps: [{ id: "step-1", sequence: 2, tool_name: "生成模拟工单", status: "running" }],
    } as AgentRun;

    render(<TaskMessage message={message} run={run} onOpen={onOpen} />);

    expect(screen.getByText("最近一步：生成模拟工单")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /模拟任务正在处理/ }));
    expect(onOpen).toHaveBeenCalledOnce();
  });
});

it("displays the committed knowledge answer in a completed task", () => {
  const run = { status: "completed", steps: [], result: { answer: "VPN 联系 IT 服务台。[1]" } } as unknown as AgentRun;
  render(<TaskMessage message={{ content: "任务已完成。" } as Message} run={run} onOpen={() => undefined} />);
  expect(screen.getByText("VPN 联系 IT 服务台。[1]")).toBeInTheDocument();
});

it("shows a requester-safe receipt summary for pending approval without misleading approval actions", () => {
  const run = {
    status: "awaiting_approval",
    simulated: false,
    steps: [{ id: "step-1", sequence: 1, tool_name: "create_ticket", status: "awaiting_approval", arguments: { summary: "VPN 无法连接" } }],
    approvals: [{ id: "ap-1", agent_step_id: "step-1", status: "pending", self_approval: false }],
    result: {},
  } as unknown as AgentRun;
  render(<TaskMessage message={{ content: "任务已提交审批。" } as Message} run={run} onOpen={() => undefined} />);
  expect(screen.getByText("申请内容：创建工单 · VPN 无法连接")).toBeInTheDocument();
  expect(screen.queryByText(/去审批/)).not.toBeInTheDocument();
});

it("labels solo-owner self-approval explicitly as confirmation rather than third-party approval", () => {
  const run = {
    status: "awaiting_approval",
    simulated: false,
    steps: [{ id: "step-1", sequence: 1, tool_name: "create_ticket", status: "awaiting_approval", arguments: { summary: "VPN 无法连接" } }],
    approvals: [{ id: "ap-1", agent_step_id: "step-1", status: "pending", self_approval: true }],
    result: {},
  } as unknown as AgentRun;
  render(<TaskMessage message={{ content: "任务已提交审批。" } as Message} run={run} onOpen={() => undefined} />);
  expect(screen.getByText("待你确认执行：创建工单 · VPN 无法连接")).toBeInTheDocument();
});

it("prefers authoritative server summary for indeterminate or reconciled failed runs without encouraging retry", () => {
  const run = {
    status: "failed",
    error: "tool_timeout",
    steps: [{ id: "step-1", sequence: 1, tool_name: "update_ticket", status: "failed" }],
    result: {
      write_outcome: "indeterminate",
      answer: "工单写入结果尚未确认，请勿重复提交，等待管理员对账。",
    },
  } as unknown as AgentRun;
  render(<TaskMessage message={{ content: "任务未完成。" } as Message} run={run} onOpen={() => undefined} />);
  expect(screen.getByText("工单写入结果尚未确认，请勿重复提交，等待管理员对账。")).toBeInTheDocument();
  expect(screen.queryByText("任务未完成。")).not.toBeInTheDocument();
  expect(agentRunErrorMessage("tool_timeout", run.result)).toContain("请勿重复提交");
  expect(agentRunErrorMessage("tool_timeout", run.result)).not.toContain("请稍后重试");
});
