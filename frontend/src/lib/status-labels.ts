const statusLabels: Record<string, string> = {
  active: "有效",
  indexed: "索引完成",
  pending: "等待处理",
  queued: "已排队",
  running: "处理中",
  cancel_requested: "正在取消",
  processing: "处理中",
  completed: "已完成",
  failed: "处理失败",
  cancelled: "已取消",
  review_required: "等待人工复核",
  rejected: "质量检查未通过",
  superseded: "已被替代",
  deleted: "已删除",
  expired: "已过期",
};

const publishStatusLabels: Record<string, string> = {
  not_required: "自动发布",
  pending: "等待验收发布",
  published: "已发布",
  rejected: "已退回",
  superseded: "已被更新版本替代",
};

const qualityStatusLabels: Record<string, string> = {
  passed: "质量通过",
  pass: "质量通过",
  degraded: "质量下降",
  warning: "质量需关注",
  review_required: "需人工复核",
  failed: "质量未通过",
  unassessed: "未评估",
  pending: "待质检",
};

const reviewStatusLabels: Record<string, string> = {
  approved: "已通过复核",
  pending: "待人工复核",
  rejected: "复核未通过",
  not_required: "免复核",
};

const redactionStatusLabels: Record<string, string> = {
  redacted: "已脱敏",
  clean: "无需脱敏",
  review_required: "脱敏待复核",
  skipped: "未脱敏",
  pending: "待脱敏",
  failed: "脱敏失败",
};

const parserProfileLabels: Record<string, string> = {
  auto: "自动",
  fast: "快速",
  balanced: "均衡",
  high_accuracy: "高精度",
  mineru_pipeline: "MinerU 流水线",
  mineru_vlm: "MinerU 视觉",
};

const jobTypeLabels: Record<string, string> = {
  ingest: "解析与索引",
  reparse: "重新解析",
  reindex: "重建索引",
  extract_graph: "构建知识图谱",
};

const memoryTypeLabels: Record<string, string> = {
  preference: "个人偏好",
  project_fact: "项目事实",
  asset_fact: "资产信息",
  task_fact: "任务信息",
};

export function statusLabel(status: string) {
  return statusLabels[status] ?? "未知状态";
}

export function publishStatusLabel(status: string) {
  return publishStatusLabels[status] ?? status;
}

export function qualityStatusLabel(status: string) {
  return qualityStatusLabels[status] ?? status;
}

export function reviewStatusLabel(status: string) {
  return reviewStatusLabels[status] ?? status;
}

export function redactionStatusLabel(status: string) {
  return redactionStatusLabels[status] ?? status;
}

export function parserProfileLabel(profile: string) {
  return parserProfileLabels[profile] ?? profile;
}

export function jobTypeLabel(type: string) {
  return jobTypeLabels[type] ?? "后台任务";
}

export function memoryTypeLabel(type: string) {
  return memoryTypeLabels[type] ?? "记忆信息";
}
