export type AgentStatusVariant = "success" | "warning" | "error" | "info" | "neutral";

const statusLabels: Record<string, string> = {
  pending: "等待开始",
  planned: "已计划",
  planning: "正在制定计划",
  running: "正在执行",
  awaiting_approval: "等待审批",
  completed: "已完成",
  rejected: "已拒绝",
  denied: "已拒绝",
  failed: "执行失败",
  cancelled: "已取消",
  skipped: "已跳过",
};

const errorMessages: Record<string, string> = {
  agent_write_permission_required: "知识库写入权限已变更，本次任务未执行。",
  "Agent write permission required": "知识库写入权限已变更，本次任务未执行。",
  agent_run_scope_mismatch: "任务与当前知识库不匹配，请重新提交。",
  approval_payload_expired: "审批已过期，请重新提交任务。",
  approval_already_decided: "该审批已处理，请刷新任务状态。",
  approval_not_found: "审批记录不存在或已失效，请刷新任务状态。",
  approval_step_not_found: "审批步骤不存在或已失效，请重新提交任务。",
  approval_forbidden: "你无权处理该审批。",
  "Approval forbidden": "你无权处理该审批。",
  agent_execution_failed: "Agent 执行失败，请重试。",
  tool_policy_denied: "任务工具不符合当前安全策略，未执行任何写入。",
  tool_failed: "任务工具执行失败，请检查参数后重试。",
  tool_timeout: "任务工具执行超时，请稍后重试。",
  external_write_indeterminate: "工单写入结果尚未确认，请勿重复提交，等待管理员对账。",
  external_write_reconciled: "已通过对账确认工单写入生效，原任务未自动继续执行，请勿重复提交。",
  workspace_budget_circuit_open: "当前工作区已达到预算上限，请稍后再试或联系管理员。",
  model_budget_exhausted: "当前模型预算已用尽，请稍后再试或联系管理员。",
};

const toolLabels: Record<string, string> = {
  create_ticket: "创建工单",
  update_ticket: "更新工单",
  get_ticket: "查询工单",
  search_tickets: "检索工单",
  search_knowledge: "检索知识库",
  search_kb: "检索知识库",
  answer_from_kb: "基于知识库回答",
};

export function agentToolLabel(toolName: string): string {
  return toolLabels[toolName] ?? toolName;
}

export function agentStatusLabel(status: string): string {
  return statusLabels[status] ?? "未知状态";
}

export function agentStatusVariant(status: string): AgentStatusVariant {
  if (status === "completed") return "success";
  if (["failed", "denied", "rejected"].includes(status)) return "error";
  if (["running", "planning", "planned"].includes(status)) return "info";
  if (["pending", "awaiting_approval"].includes(status)) return "warning";
  return "neutral";
}

export function agentErrorMessage(error: string): string {
  if (errorMessages[error]) return errorMessages[error];
  if (/[一-鿿]/.test(error)) return error;
  return "任务执行失败，请重试。";
}

export function agentRunErrorMessage(
  error: string,
  result?: Record<string, unknown> | null,
): string {
  const writeOutcome = typeof result?.write_outcome === "string" ? result.write_outcome : "";
  if (writeOutcome === "indeterminate") {
    return errorMessages.external_write_indeterminate;
  }
  if (writeOutcome === "reconciled_succeeded" || error === "external_write_reconciled") {
    return errorMessages.external_write_reconciled;
  }
  if (writeOutcome === "reconciled_not_found") {
    return "已确认本次写入未发生，新的操作申请正在等待审批。";
  }
  return agentErrorMessage(error);
}
