"use client";

import { useState } from "react";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { StatusBadge } from "@/components/ui/status-badge";
import type { DocumentVersion, TrialRetrievalResult } from "@/lib/api/types";
import {
  parserProfileLabel,
  publishStatusLabel,
  qualityStatusLabel,
  redactionStatusLabel,
  reviewStatusLabel,
  statusLabel,
} from "@/lib/status-labels";
import { PreviewEvalPanel, type PreviewEvalActions } from "./preview-eval-panel";
import { TrialRetrievalPanel } from "./trial-retrieval-panel";

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(new Date(value));
}

function formatBytes(value: number) {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

export type PublishDecision = "publish" | "reject";

type VersionsPanelProps = {
  versions: DocumentVersion[];
  canReview: boolean;
  busyId: string;
  onReview: (versionId: string, decision: "approve" | "reject") => Promise<void>;
  onPreview: (versionId: string) => Promise<void>;
  onPublish?: (versionId: string, decision: PublishDecision) => Promise<void>;
  onTrial?: (versionId: string, query: string) => Promise<TrialRetrievalResult>;
  previewEval?: PreviewEvalActions;
};

function publishVariant(version: DocumentVersion) {
  if (version.publish_status === "published" && version.is_current) return "success" as const;
  if (version.publish_status === "pending") return "warning" as const;
  if (version.publish_status === "rejected") return "error" as const;
  return "neutral" as const;
}

export function VersionsPanel({
  versions,
  canReview,
  busyId,
  onReview,
  onPreview,
  onPublish,
  onTrial,
  previewEval,
}: VersionsPanelProps) {
  const [trialVersionId, setTrialVersionId] = useState("");
  const currentVersion = versions.find((version) => version.is_current);
  const waitingReview = versions.find((version) => version.review_status === "pending");
  const waitingPublish = versions.find((version) => version.publish_status === "pending");
  // A published/rejected version cannot be trialled any more; drop the panel.
  const trialVersion = versions.find(
    (version) => version.id === trialVersionId && version.publish_status === "pending" && version.index_status === "indexed",
  );
  const evaluable = versions.find(
    (version) => version.publish_status === "pending" && version.index_status === "indexed",
  );

  return (
    <div className="space-y-4">
      {currentVersion && waitingReview ? (
        <Alert variant="info">
          线上仍使用 v{currentVersion.version_no}，v{waitingReview.version_no} 等待复核。
        </Alert>
      ) : null}
      {waitingPublish ? (
        <Alert variant="info">
          {currentVersion ? `线上仍使用 v${currentVersion.version_no}，` : "尚无已发布版本，"}
          v{waitingPublish.version_no} 已完成索引，等待验收发布；普通用户在发布前看不到它。
        </Alert>
      ) : null}
      <ol className="divide-y divide-slate-200 overflow-hidden rounded-lg border border-slate-200 bg-white">
        {versions.map((version) => {
          const chunking = version.processing_summary?.chunking;
          const corrections = version.processing_summary?.correction_count ?? 0;
          const publishPending = version.publish_status === "pending" && version.index_status === "indexed";
          const publishLabel = version.publish_status === "published" && !version.is_current
            ? "曾发布，已被替代"
            : publishStatusLabel(version.publish_status);
          const qualityText = `${qualityStatusLabel(version.quality_status)}${version.quality_score != null ? ` ${version.quality_score.toFixed(2)}` : ""}`;
          const statusParts = [
            statusLabel(version.index_status),
            qualityText,
            version.review_status !== "not_required" ? reviewStatusLabel(version.review_status) : "",
            redactionStatusLabel(version.redaction_status),
          ].filter(Boolean);

          return (
            <li key={version.id} className="space-y-2.5 p-4">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-sm font-semibold text-slate-950">
                    v{version.version_no}
                    {version.is_current ? <span className="ml-1 text-xs font-medium text-brand-700">当前生效</span> : null}
                  </span>
                  <StatusBadge variant={publishVariant(version)} dot={version.publish_status === "pending"}>
                    {publishLabel}
                  </StatusBadge>
                </div>
                <span className="text-xs tabular-nums text-slate-500">{formatDate(version.created_at)}</span>
              </div>

              <p className="text-xs leading-5 text-slate-600">
                {formatBytes(version.size_bytes)} · {version.page_count} 页
                {chunking ? ` · 分段 ${chunking.max_tokens}/${chunking.overlap_tokens}` : ""}
                {corrections ? ` · ${corrections} 处修正` : ""}
                {" · "}解析 {parserProfileLabel(version.parser_profile || "fast")}
              </p>

              <p className="text-xs leading-5 text-slate-500">{statusParts.join(" · ")}</p>

              <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                <Button size="xs" variant="secondary" loading={busyId === version.id} onClick={() => void onPreview(version.id)}>预览</Button>
                {canReview && version.review_status === "pending" ? (
                  <>
                    <Button size="xs" loading={busyId === version.id} onClick={() => void onReview(version.id, "approve")}>批准</Button>
                    <Button size="xs" variant="danger-ghost" loading={busyId === version.id} onClick={() => void onReview(version.id, "reject")}>拒绝</Button>
                  </>
                ) : null}
                {canReview && publishPending && onPublish ? (
                  <>
                    {onTrial ? (
                      <Button
                        size="xs"
                        variant="secondary"
                        aria-pressed={trialVersionId === version.id}
                        onClick={() => setTrialVersionId((current) => (current === version.id ? "" : version.id))}
                      >
                        试问
                      </Button>
                    ) : null}
                    <Button size="xs" loading={busyId === version.id} onClick={() => void onPublish(version.id, "publish")}>发布</Button>
                    <Button size="xs" variant="danger-ghost" loading={busyId === version.id} onClick={() => void onPublish(version.id, "reject")}>退回</Button>
                  </>
                ) : null}
              </div>
            </li>
          );
        })}
      </ol>
      {canReview && evaluable && previewEval ? (
        <PreviewEvalPanel key={evaluable.id} versionId={evaluable.id} versionNo={evaluable.version_no} actions={previewEval} />
      ) : null}
      {trialVersion && onTrial ? (
        <TrialRetrievalPanel versionNo={trialVersion.version_no} onRun={(query) => onTrial(trialVersion.id, query)} />
      ) : null}
    </div>
  );
}
