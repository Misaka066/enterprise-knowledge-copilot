"use client";

import { ChangeEvent, FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useParams, useSearchParams } from "next/navigation";
import {
  deleteDocument,
  getParsePreview,
  listDocumentAssets,
  listDocumentReviewQueue,
  listDocumentVersions,
  listDocuments,
  listJobs,
  publishDocumentVersion,
  renameDocument,
  updateDocumentApplicability,
  reindexDocument,
  previewCleaning,
  reparseDocument,
  reviewDocumentVersion,
  submitDocumentCorrections,
  trialRetrieval,
  uploadDocument,
} from "@/lib/api/domains/documents";
import { updateKnowledgeBase } from "@/lib/api/domains/knowledge-bases";
import { useAppSession } from "@/components/app-session-provider";
import type {
  Document,
  DocumentApplicabilityUpdate,
  DocumentAsset,
  DocumentVersion,
  IngestJob,
  KnowledgeBasePublishPolicy,
  ParsePreview,
} from "@/lib/api/types";
import { PreviewPanel, type CorrectionItem } from "@/features/documents/preview-panel";
import { ReparseDialog, type ReparseSubmission } from "@/features/documents/reparse-dialog";
import { VersionsPanel, type PublishDecision } from "@/features/documents/versions-panel";
import { isPreviewRun, previewVersionIds } from "@/features/eval/evidence";
import { listEvalRuns, runEval } from "@/lib/api/domains/eval";
import { ApplicabilityDialog } from "@/features/documents/applicability-dialog";
import { applicabilityLabel, applicabilityLapsed, applicabilityPeriod } from "@/features/workbench/evidence";
import { Alert } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { ModalDialog } from "@/components/ui/modal-dialog";
import { TextInputDialog } from "@/components/ui/text-input-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { Disclosure } from "@/components/ui/disclosure";
import { Input, Select } from "@/components/ui/input";
import { useKbWorkspace } from "@/components/kb-workspace-context";
import { ListSkeleton } from "@/components/ui/skeleton";
import { StatusBadge } from "@/components/ui/status-badge";
import { DropdownMenu, dropdownItemClassName } from "@/components/ui/dropdown-menu";
import { Drawer } from "@/components/ui/drawer";
import { describeIngestError } from "@/lib/ingest-error";
import { RedactionAllowlistPanel } from "@/features/documents/redaction-allowlist-panel";
import { jobTypeLabel, statusLabel } from "@/lib/status-labels";

function formatDate(value: string) {
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).format(new Date(value));
}

function newestVersion(versions: DocumentVersion[] | undefined): DocumentVersion | undefined {
  if (!versions?.length) return undefined;
  return versions.reduce((newest, version) => (version.version_no > newest.version_no ? version : newest));
}

function isGovernanceCandidate(version: DocumentVersion) {
  return version.review_status === "pending" || version.index_status === "candidate" || version.publish_status === "pending";
}

const publishPolicyOptions: Array<{ value: KnowledgeBasePublishPolicy; label: string; hint: string }> = [
  { value: "auto", label: "自动发布", hint: "索引完成后立即对用户生效" },
  { value: "review", label: "验收后发布", hint: "索引完成后由所有者试问验收，再发布给用户" },
];

export default function DocumentsPage() {
  const params = useParams<{ id: string }>();
  const kbId = params.id;
  const { token } = useAppSession();
  const { knowledgeBase, refreshKnowledgeBase } = useKbWorkspace();
  const canWrite = knowledgeBase?.current_user_permission !== "read" && Boolean(knowledgeBase);
  const canReview = knowledgeBase?.current_user_permission === "owner";
  const searchParams = useSearchParams();
  const targetDocumentId = searchParams.get("document") ?? "";
  const targetVersions = searchParams.get("panel") === "versions";
  const targetChunkId = searchParams.get("chunk") ?? "";
  const fileInputRef = useRef<HTMLInputElement>(null);
  const handledTargetKey = useRef("");
  const previewKeyByDocument = useRef<Record<string, string>>({});
  const [items, setItems] = useState<Document[]>([]);
  const [jobs, setJobs] = useState<IngestJob[]>([]);
  const [versionsByDocument, setVersionsByDocument] = useState<Record<string, DocumentVersion[]>>({});
  const [reviewQueue, setReviewQueue] = useState<DocumentVersion[]>([]);
  const [reviewOnly, setReviewOnly] = useState(false);
  const [docSearch, setDocSearch] = useState("");
  const [docStatusFilter, setDocStatusFilter] = useState<"all" | "processing" | "failed">("all");
  const [previewByDocument, setPreviewByDocument] = useState<Record<string, ParsePreview>>({});
  const [assetsByDocument, setAssetsByDocument] = useState<Record<string, DocumentAsset[]>>({});
  const [expandedDocumentId, setExpandedDocumentId] = useState("");
  const [expandedPanel, setExpandedPanel] = useState<"versions" | "preview" | "">("");
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploadError, setUploadError] = useState("");
  const [busyId, setBusyId] = useState("");
  const [renameTarget, setRenameTarget] = useState<Document | null>(null);
  const [applicabilityTarget, setApplicabilityTarget] = useState<Document | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<Document | null>(null);
  const [deleteError, setDeleteError] = useState("");
  const [reviewTarget, setReviewTarget] = useState<{
    documentId: string;
    versionId: string;
    decision: "approve" | "reject";
  } | null>(null);
  const [reviewError, setReviewError] = useState("");
  const [publishTarget, setPublishTarget] = useState<{
    documentId: string;
    versionId: string;
    decision: PublishDecision;
  } | null>(null);
  const [publishError, setPublishError] = useState("");
  const [reparseTarget, setReparseTarget] = useState<Document | null>(null);
  const [reparseError, setReparseError] = useState("");
  const [policySaving, setPolicySaving] = useState(false);
  const loadRequestId = useRef(0);

  const latestJobByDocument = useMemo(() => {
    const result: Record<string, IngestJob> = {};
    for (const job of [...jobs].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))) {
      if (job.document_id && !result[job.document_id]) result[job.document_id] = job;
    }
    return result;
  }, [jobs]);
  const activeCount = jobs.filter((job) => ["pending", "running", "cancel_requested"].includes(job.status)).length;
  const failedCount = items.filter((item) => latestJobByDocument[item.id]?.status === "failed" || item.status === "failed").length;
  const expandedDocument = useMemo(
    () => items.find((item) => item.id === expandedDocumentId) ?? null,
    [expandedDocumentId, items],
  );
  const visibleItems = useMemo(() => {
    const q = docSearch.trim().toLowerCase();
    const reviewDocumentIds = reviewOnly ? new Set(reviewQueue.map((version) => version.document_id)) : null;
    return items.filter((item) => {
      if (reviewDocumentIds && !reviewDocumentIds.has(item.id)) return false;
      if (q && !item.filename.toLowerCase().includes(q)) return false;
      if (docStatusFilter === "processing") {
        const jobStatus = latestJobByDocument[item.id]?.status;
        if (!["pending", "running", "cancel_requested"].includes(jobStatus ?? item.status)) return false;
      } else if (docStatusFilter === "failed") {
        const jobStatus = latestJobByDocument[item.id]?.status;
        if (jobStatus !== "failed" && item.status !== "failed") return false;
      }
      return true;
    });
  }, [docSearch, docStatusFilter, items, latestJobByDocument, reviewOnly, reviewQueue]);

  const load = useCallback(async (background = false) => {
    const currentRequest = ++loadRequestId.current;
    if (!token) {
      setLoading(false);
      return;
    }
    if (!background) setLoading(true);
    setError("");
    try {
      const [documents, nextJobs, pendingReviews] = await Promise.all([
        listDocuments(token, kbId),
        listJobs(token, kbId, { latestPerDocument: true }),
        listDocumentReviewQueue(token, kbId),
      ]);
      if (loadRequestId.current !== currentRequest) return;
      setItems(documents);
      setJobs(nextJobs);
      setReviewQueue(pendingReviews);
    } catch (err) {
      if (loadRequestId.current !== currentRequest) return;
      setError(err instanceof Error ? err.message : "文档加载失败");
    } finally {
      if (loadRequestId.current === currentRequest) setLoading(false);
    }
  }, [kbId, token]);

  const loadPreview = useCallback(async (
    documentId: string,
    chunkId = "",
  ): Promise<boolean> => {
    const previewKey = `${documentId}:${chunkId}`;
    if (
      previewByDocument[documentId]
      && previewKeyByDocument.current[documentId] === previewKey
    ) return true;
    setBusyId(documentId);
    try {
      const [preview, assets] = await Promise.all([
        getParsePreview(token, documentId, chunkId ? { chunkId } : {}),
        listDocumentAssets(token, documentId),
      ]);
      previewKeyByDocument.current[documentId] = previewKey;
      setPreviewByDocument((current) => ({ ...current, [documentId]: preview }));
      setAssetsByDocument((current) => ({ ...current, [documentId]: assets }));
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : "解析预览加载失败");
      return false;
    } finally {
      setBusyId("");
    }
  }, [previewByDocument, token]);

  useEffect(() => {
    void load();
    return () => {
      loadRequestId.current += 1;
    };
  }, [load]);

  useEffect(() => {
    if (!token || !jobs.some((job) => ["pending", "running", "cancel_requested"].includes(job.status))) return;
    const timer = window.setInterval(() => void load(true), 5000);
    return () => window.clearInterval(timer);
  }, [jobs, load, token]);

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    setFile(event.target.files?.[0] ?? null);
  }

  async function handleUpload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token || !file) return;
    setUploading(true);
    setUploadError("");
    setNotice("");
    try {
      const created = await uploadDocument(token, kbId, file);
      setItems((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      setFile(null);
      if (fileInputRef.current) fileInputRef.current.value = "";
      setNotice("文档已上传，解析任务将在后台继续处理。");
      setUploadOpen(false);
      await Promise.all([load(true), refreshKnowledgeBase()]);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "上传失败");
    } finally {
      setUploading(false);
    }
  }

  const loadVersions = useCallback(async (documentId: string) => {
    if (versionsByDocument[documentId]) return;
    setBusyId(documentId);
    try {
      const versions = await listDocumentVersions(token, documentId);
      setVersionsByDocument((current) => ({ ...current, [documentId]: versions }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "版本加载失败");
    } finally {
      setBusyId("");
    }
  }, [token, versionsByDocument]);

  const previewVersion = useCallback(async (documentId: string, versionId: string, offset = 0): Promise<boolean> => {
    setBusyId(versionId);
    try {
      const preview = await getParsePreview(token, documentId, { versionId, offset });
      previewKeyByDocument.current[documentId] = `${documentId}:version:${versionId}`;
      setPreviewByDocument((current) => ({ ...current, [documentId]: preview }));
      setExpandedPanel("preview");
      return true;
    } catch (err) {
      setError(err instanceof Error ? err.message : "候选预览加载失败");
      return false;
    } finally {
      setBusyId("");
    }
  }, [token]);

  const previewPage = useCallback(async (documentId: string, offset: number) => {
    const current = previewByDocument[documentId];
    if (!current) return;
    setBusyId(current.document_version_id);
    try {
      const preview = await getParsePreview(token, documentId, {
        versionId: current.document_version_id,
        offset,
        limit: current.limit,
      });
      setPreviewByDocument((state) => ({ ...state, [documentId]: preview }));
    } catch (err) {
      setError(err instanceof Error ? err.message : "解析预览加载失败");
    } finally {
      setBusyId("");
    }
  }, [previewByDocument, token]);

  const findCandidateVersion = useCallback(async (documentId: string): Promise<DocumentVersion | undefined> => {
    const queued = reviewQueue.find((version) => version.document_id === documentId);
    if (queued) return queued;
    const existing = versionsByDocument[documentId];
    if (existing) {
      return existing.find(isGovernanceCandidate);
    }
    const versions = await listDocumentVersions(token, documentId);
    setVersionsByDocument((current) => ({ ...current, [documentId]: versions }));
    return versions.find(isGovernanceCandidate);
  }, [reviewQueue, token, versionsByDocument]);

  const previewDocument = useCallback(async (doc: Document, chunkId = "") => {
    if (!doc.current_version_id && !doc.current_version_no) {
      const candidate = await findCandidateVersion(doc.id);
      if (candidate) {
        return previewVersion(doc.id, candidate.id);
      }
    }
    return loadPreview(doc.id, chunkId);
  }, [findCandidateVersion, loadPreview, previewVersion]);

  useEffect(() => {
    const targetKey = `${targetDocumentId}:${targetChunkId}:${targetVersions}`;
    if (
      loading
      || handledTargetKey.current === targetKey
      || !targetDocumentId
      || !items.some((item) => item.id === targetDocumentId)
    ) return;
    handledTargetKey.current = targetKey;
    const targetDocument = items.find((item) => item.id === targetDocumentId);
    if (!targetDocument) return;
    setExpandedDocumentId(targetDocumentId);
    if (targetVersions) {
      setExpandedPanel("versions");
      void loadVersions(targetDocumentId).then(() => {
        if (handledTargetKey.current === targetKey) {
          document.getElementById(`document-${targetDocumentId}`)?.scrollIntoView?.({ block: "start" });
        }
      });
      return;
    }
    setExpandedPanel("preview");
    void previewDocument(targetDocument, targetChunkId).then((loaded) => {
      if (!loaded || handledTargetKey.current !== targetKey) return;
      window.requestAnimationFrame(() => {
        const target = document.getElementById(targetChunkId ? `chunk-${targetChunkId}` : `document-${targetDocumentId}`);
        target?.scrollIntoView({ block: "center" });
        target?.focus({ preventScroll: true });
      });
    });
  }, [items, loading, targetChunkId, targetDocumentId, targetVersions, loadVersions, previewDocument]);

  async function toggleDetails(documentId: string, panel: "versions" | "preview") {
    if (expandedDocumentId === documentId && expandedPanel === panel) {
      setExpandedDocumentId("");
      setExpandedPanel("");
      return;
    }
    setExpandedDocumentId(documentId);
    setExpandedPanel(panel);
    if (panel === "versions") await loadVersions(documentId);
    else {
      const doc = items.find((item) => item.id === documentId);
      if (doc) await previewDocument(doc, documentId === targetDocumentId ? targetChunkId : "");
    }
  }

  async function queueReindex(documentId: string) {
    setBusyId(documentId);
    setError("");
    setNotice("");
    try {
      await reindexDocument(token, documentId);
      setNotice("已提交重建索引任务。");
      await load(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "重建索引失败");
    } finally {
      setBusyId("");
    }
  }

  async function submitReparse(submission: ReparseSubmission) {
    if (!reparseTarget) return;
    const documentId = reparseTarget.id;
    setBusyId(documentId);
    setReparseError("");
    setNotice("");
    try {
      await reparseDocument(token, documentId, submission.parserProfile, {
        chunkMaxTokens: submission.chunkMaxTokens,
        chunkOverlapTokens: submission.chunkOverlapTokens,
        removeRepeatedEdges: submission.removeRepeatedEdges,
        keepHashes: submission.keepHashes,
      });
      setReparseTarget(null);
      setVersionsByDocument((current) => {
        const copy = { ...current };
        delete copy[documentId];
        return copy;
      });
      setNotice("已提交重新解析任务，新的候选版本会在治理与发布流程完成后生效。");
      await load(true);
    } catch (err) {
      setReparseError(err instanceof Error ? err.message : "重新解析失败");
    } finally {
      setBusyId("");
    }
  }

  async function changePublishPolicy(policy: KnowledgeBasePublishPolicy) {
    if (!knowledgeBase || policy === knowledgeBase.publish_policy) return;
    setPolicySaving(true);
    setError("");
    setNotice("");
    try {
      await updateKnowledgeBase(token, kbId, { publish_policy: policy });
      await refreshKnowledgeBase();
      setNotice(policy === "review" ? "已切换为验收后发布：新索引的版本将等待所有者验收。" : "已切换为自动发布：新索引的版本将立即生效。");
    } catch (err) {
      setError(err instanceof Error ? err.message : "发布策略更新失败");
    } finally {
      setPolicySaving(false);
    }
  }

  async function submitPublish(reason: string) {
    if (!publishTarget) return;
    const { documentId, versionId, decision } = publishTarget;
    setBusyId(versionId);
    setPublishError("");
    try {
      const result = await publishDocumentVersion(token, versionId, decision, reason);
      const versions = await listDocumentVersions(token, documentId);
      setVersionsByDocument((current) => ({ ...current, [documentId]: versions }));
      if (result.publish_status === "published") setNotice("版本已发布，用户现在会检索到新内容。");
      else if (result.publish_status === "superseded") setNotice("该版本已被更新的已发布版本替代，未做发布。");
      else setNotice("该版本已退回，线上内容保持不变。");
      setPublishTarget(null);
      await Promise.all([load(true), refreshKnowledgeBase()]);
    } catch (err) {
      setPublishError(err instanceof Error ? err.message : "发布操作失败");
    } finally {
      setBusyId("");
    }
  }

  async function submitCorrections(documentId: string, versionId: string, items: CorrectionItem[], reason: string) {
    const result = await submitDocumentCorrections(token, documentId, versionId, items, reason);
    setVersionsByDocument((current) => {
      const copy = { ...current };
      delete copy[documentId];
      return copy;
    });
    setNotice(`已提交 ${result.corrected_chunks} 处修正，生成 v${result.version_no} 并开始重新索引。`);
    await load(true);
    return { version_no: result.version_no };
  }

  async function openReparse(doc: Document) {
    setReparseError("");
    // Prefill from the newest version: it carries the document's accumulated
    // chunking and corrections, which the new candidate will inherit.
    if (!versionsByDocument[doc.id]) {
      try {
        const versions = await listDocumentVersions(token, doc.id);
        setVersionsByDocument((current) => ({ ...current, [doc.id]: versions }));
      } catch (err) {
        setError(err instanceof Error ? err.message : "版本加载失败");
      }
    }
    setReparseTarget(doc);
  }

  async function reviewVersion(
    documentId: string,
    versionId: string,
    decision: "approve" | "reject",
  ) {
    // finding-05: window.prompt 在企业 iframe/移动端会静默返回 null，审批人以为
    // 批准了实则无操作。改用受控 TextInputDialog，取消与提交明确区分。
    setReviewError("");
    setReviewTarget({ documentId, versionId, decision });
  }

  async function submitReview(reason: string) {
    if (!reviewTarget) return;
    const { documentId, versionId, decision } = reviewTarget;
    // REV-104: 不要在提交前清 reviewTarget——否则 TextInputDialog 的 busy
    // 恒 false，用户在请求飞行期间看不到"正在提交"，且 onCancel 的 busy 防护失效。
    // 成功后才清；失败时保留 dialog 让用户重试或显式取消。
    setBusyId(versionId);
    setReviewError("");
    try {
      await reviewDocumentVersion(token, versionId, decision, reason);
      const versions = await listDocumentVersions(token, documentId);
      setVersionsByDocument((current) => ({ ...current, [documentId]: versions }));
      setNotice(decision === "approve" ? "已批准，索引任务已提交。" : "该版本已拒绝。");
      setReviewTarget(null);
      await load(true);
    } catch (err) {
      setReviewError(err instanceof Error ? err.message : "复核失败");
    } finally {
      setBusyId("");
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return;
    setBusyId(deleteTarget.id);
    setDeleteError("");
    try {
      await deleteDocument(token, deleteTarget.id);
      setItems((current) => current.filter((item) => item.id !== deleteTarget.id));
      if (expandedDocumentId === deleteTarget.id) {
        setExpandedDocumentId("");
        setExpandedPanel("");
      }
      setDeleteTarget(null);
      setNotice("文档已删除。");
      await refreshKnowledgeBase();
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : "删除失败");
    } finally {
      setBusyId("");
    }
  }

  async function confirmRename(filename: string) {
    if (!renameTarget) return;
    setBusyId(renameTarget.id);
    setError("");
    setNotice("");
    try {
      const renamed = await renameDocument(token, renameTarget.id, filename);
      setItems((current) => current.map((item) => (
        item.id === renamed.id ? { ...item, ...renamed } : item
      )));
      setRenameTarget(null);
      setNotice("文档名称已更新。");
    } finally {
      setBusyId("");
    }
  }

  async function confirmApplicability(changes: DocumentApplicabilityUpdate) {
    if (!applicabilityTarget) return;
    setBusyId(applicabilityTarget.id);
    setError("");
    setNotice("");
    try {
      await updateDocumentApplicability(token, applicabilityTarget.id, changes);
      setApplicabilityTarget(null);
      setNotice("适用期已更新。");
      // A replacement changes the replaced document's status too.
      await load(true);
    } finally {
      setBusyId("");
    }
  }

  if (!token) return null;

  return (
    <main className="space-y-5">
      {!canWrite ? (
        <Alert variant="info">当前权限为只读，你可以查看文档、版本和解析片段，但不能上传或修改内容。</Alert>
      ) : null}

      <div className="space-y-3 rounded-lg border border-slate-200 bg-white p-4">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <Input
            aria-label="按文件名搜索文档"
            type="search"
            containerClassName="w-full sm:w-60"
            value={docSearch}
            onChange={(event) => setDocSearch(event.target.value)}
            placeholder="按文件名搜索文档…"
          />
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="文档状态筛选">
            <button
              type="button"
              onClick={() => { setDocStatusFilter("all"); setReviewOnly(false); }}
              className={`min-h-9 rounded-lg border px-3 font-medium transition-colors ${!reviewOnly && docStatusFilter === "all" ? "border-brand-600 bg-brand-50 text-brand-700" : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"}`}
            >
              全部 <strong className="ml-0.5 font-mono font-semibold">{items.length}</strong>
            </button>
            <button
              type="button"
              onClick={() => { setReviewOnly(false); setDocStatusFilter((current) => current === "processing" ? "all" : "processing"); }}
              className={`min-h-9 rounded-lg border px-3 font-medium transition-colors ${!reviewOnly && docStatusFilter === "processing" ? "border-sky-600 bg-sky-50 text-sky-800" : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"}`}
            >
              处理中 <strong className="ml-0.5 font-mono font-semibold text-sky-700">{activeCount}</strong>
            </button>
            <button
              type="button"
              onClick={() => { setReviewOnly(false); setDocStatusFilter((current) => current === "failed" ? "all" : "failed"); }}
              className={`min-h-9 rounded-lg border px-3 font-medium transition-colors ${!reviewOnly && docStatusFilter === "failed" ? "border-red-600 bg-red-50 text-red-800" : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"}`}
            >
              失败 <strong className="ml-0.5 font-mono font-semibold text-red-700">{failedCount}</strong>
            </button>
            <button
              type="button"
              className={`min-h-9 rounded-lg border px-3 font-medium transition-colors ${reviewOnly ? "border-amber-500 bg-amber-50 text-amber-900" : "border-slate-200 bg-white text-amber-800 hover:bg-amber-50/50"}`}
              onClick={() => { setDocStatusFilter("all"); setReviewOnly((current) => !current); }}
            >
              {reviewQueue.length} 个待复核/待验收{reviewOnly ? "（仅显示）" : ""}
            </button>
          </div>
          <div className="flex flex-wrap items-center gap-2 sm:ml-auto">
            {knowledgeBase ? (
              <span className="flex items-center gap-2">
                <label htmlFor="publish-policy" className="whitespace-nowrap text-xs font-medium text-slate-700">发布策略</label>
                {canReview ? (
                  <Select
                    id="publish-policy"
                    containerClassName="w-auto"
                    title={publishPolicyOptions.find((option) => option.value === knowledgeBase.publish_policy)?.hint}
                    value={knowledgeBase.publish_policy}
                    disabled={policySaving}
                    onChange={(event) => void changePublishPolicy(event.target.value as KnowledgeBasePublishPolicy)}
                    className="h-9 w-auto py-1 text-xs font-medium"
                  >
                    {publishPolicyOptions.map((option) => (
                      <option key={option.value} value={option.value} title={option.hint}>{option.label}</option>
                    ))}
                  </Select>
                ) : (
                  <span id="publish-policy" className="text-xs text-slate-700">
                    {publishPolicyOptions.find((option) => option.value === knowledgeBase.publish_policy)?.label ?? knowledgeBase.publish_policy}
                  </span>
                )}
              </span>
            ) : null}
            {canWrite ? <Button type="button" size="sm" onClick={() => { setUploadError(""); setUploadOpen(true); }}>上传文档</Button> : null}
          </div>
        </div>
        {(docSearch || reviewOnly || docStatusFilter !== "all") ? (
          <p className="text-xs text-slate-500">
            当前显示 {visibleItems.length} / {items.length} 份文档
          </p>
        ) : null}
      </div>

      {knowledgeBase && canReview ? (
        <RedactionAllowlistPanel
          token={token}
          knowledgeBase={knowledgeBase}
          onSaved={async () => { await Promise.all([load(true), refreshKnowledgeBase()]); }}
        />
      ) : null}

      {error ? <Alert variant="error">{error}</Alert> : null}
      {notice ? <Alert variant="success" dismissible>{notice}</Alert> : null}

      <section aria-labelledby="document-list-title" className="space-y-3">
        <h2 id="document-list-title" className="sr-only">知识库文档</h2>
        {loading ? <ListSkeleton /> : visibleItems.length === 0 ? (
          <EmptyState
            title={docSearch || docStatusFilter !== "all" ? "没有匹配的文档" : reviewOnly ? "当前没有待处理文档" : "知识库还没有文档"}
            description={docSearch || docStatusFilter !== "all" ? "请调整文件名关键词或状态筛选条件。" : reviewOnly ? "所有候选版本均已复核或发布。" : "上传本地文档后将自动解析并建立索引。"}
            iconType={docSearch || docStatusFilter !== "all" ? "search" : "database"}
          />
        ) : (
          <div className="overflow-hidden rounded-lg border border-slate-200 bg-white">
            {visibleItems.map((doc, index) => {
              const job = latestJobByDocument[doc.id];
              const jobError = describeIngestError(job?.error);
              const pendingVersion = reviewQueue.filter((version) => version.document_id === doc.id && version.publish_status === "pending").sort((a, b) => b.version_no - a.version_no)[0];
              const effectiveStatus = job?.status ?? doc.status;
              const showJobBadge = Boolean(job && (job.status !== "completed" || doc.status !== "indexed"));
              return (
                <article id={`document-${doc.id}`} tabIndex={-1} key={doc.id} className={`${index > 0 ? "border-t border-slate-200" : ""} scroll-mt-32 transition-colors hover:bg-slate-50/70 focus:outline-none`}>
                  <div className="flex flex-col gap-3 px-4 py-3.5 lg:flex-row lg:items-center lg:justify-between lg:px-5">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="min-w-0 max-w-full text-sm font-semibold text-slate-950">
                          <button
                            type="button"
                            onClick={() => void toggleDetails(doc.id, "preview")}
                            className="block max-w-full truncate rounded-sm text-left transition-colors hover:text-brand-700 hover:underline focus-visible:underline"
                          >
                            {doc.filename}
                          </button>
                        </h3>
                        <StatusBadge status={doc.status} dot={doc.status !== "indexed"}>{statusLabel(doc.status)}</StatusBadge>
                        {showJobBadge && job ? <StatusBadge status={job.status}>{jobTypeLabel(job.type)} · {statusLabel(job.status)}</StatusBadge> : null}
                      </div>
                      <p className="mt-1.5 flex flex-wrap gap-x-3 gap-y-1 text-xs text-slate-600">
                        <span>{doc.mime_type || "未知类型"}</span>
                        <span>{doc.current_version_no ? `当前版本 v${doc.current_version_no}` : "尚无可用版本"}</span>
                        <span>更新于 {formatDate(doc.updated_at ?? doc.created_at)}</span>
                        {doc.applicability && doc.applicability.status !== "unspecified" ? (
                          <span aria-label="适用状态" className={applicabilityLapsed(doc.applicability) ? "font-medium text-amber-800" : "text-slate-700"}>
                            {applicabilityLabel(doc.applicability.status)}
                            {applicabilityPeriod(doc.applicability) ? `（${applicabilityPeriod(doc.applicability)}）` : ""}
                          </span>
                        ) : null}
                      </p>
                      {pendingVersion ? <p className="mt-2 text-sm text-amber-900">v{pendingVersion.version_no} 等待验收发布，{doc.current_version_no ? `当前对用户生效的仍是 v${doc.current_version_no}` : "尚无对用户生效的版本"}。</p> : null}
                      {doc.applicability?.possible_conflicts?.length ? (
                        <p aria-label="可能重复的现行文档" className="mt-1 text-xs leading-5 text-amber-900">
                          可能与{doc.applicability.possible_conflicts.map((item) => `《${item.filename}》`).join("")}是同一事项的不同版本，目前都会用于回答
                          {canReview ? "；如一份已替代另一份，请在“适用期…”中设置替代关系" : ""}。
                        </p>
                      ) : null}
                      {job && (job.status === "pending" || job.status === "running") ? (
                        <div className="mt-2 flex max-w-xl items-center gap-3">
                          <div className="h-1.5 flex-1 overflow-hidden rounded-full bg-slate-100">
                            <div
                              className="h-full bg-brand-600"
                              style={{ width: `${Math.max(0, Math.min(100, job.progress))}%` }}
                            />
                          </div>
                          <span className="text-xs text-slate-600">{job.progress}%</span>
                        </div>
                      ) : null}
                      {jobError ? <div className="mt-2 text-xs text-red-700">
                        <p className="font-medium">{jobError.message}</p>
                        {jobError.technicalDetail ? (
                          <Disclosure variant="inline" title="技术详情" className="mt-1" summaryClassName="text-red-700 hover:text-red-900">
                            <code className="block break-all text-red-800">{jobError.technicalDetail}</code>
                          </Disclosure>
                        ) : null}
                      </div> : null}
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      {canReview && pendingVersion ? <Button size="sm" variant="secondary" onClick={() => void toggleDetails(doc.id, "versions")}>验收并发布 v{pendingVersion.version_no}</Button> : null}
                      {canReview && effectiveStatus === "failed" ? <Button size="sm" variant="secondary" loading={busyId === doc.id} onClick={() => void openReparse(doc)}>{jobError?.requiresConfiguration ? "修复配置后重新解析" : "重新解析"}</Button> : null}
                      <Button size="sm" variant="secondary" onClick={() => void toggleDetails(doc.id, "preview")}>解析预览</Button>
                      <DropdownMenu ariaLabel={`${doc.filename} 更多操作`} className="w-44" trigger={<Button type="button" variant="secondary" size="sm">更多操作</Button>}>
                          <button role="menuitem" type="button" onClick={() => void toggleDetails(doc.id, "versions")} className={`${dropdownItemClassName} text-xs`}>查看版本</button>
                          {canWrite ? <button role="menuitem" type="button" onClick={() => setRenameTarget(doc)} className={`${dropdownItemClassName} text-xs`}>重命名</button> : null}
                          {canReview ? <>
                            <button role="menuitem" type="button" onClick={() => setApplicabilityTarget(doc)} className={`${dropdownItemClassName} text-xs`}>适用期…</button>
                            <button role="menuitem" type="button" onClick={() => void openReparse(doc)} className={`${dropdownItemClassName} text-xs`}>重新解析…</button>
                            <button role="menuitem" type="button" onClick={() => void queueReindex(doc.id)} className={`${dropdownItemClassName} text-xs`}>重建索引</button>
                          </> : null}
                          {canWrite ? <button role="menuitem" type="button" onClick={() => { setDeleteError(""); setDeleteTarget(doc); }} className={`${dropdownItemClassName} text-xs font-medium text-red-700 hover:bg-red-50`}>删除文档</button> : null}
                      </DropdownMenu>
                    </div>
                  </div>

                </article>
              );
            })}
          </div>
        )}
      </section>

      <Drawer
        open={Boolean(expandedDocument)}
        title={expandedPanel === "versions" ? "版本记录" : "解析预览"}
        onClose={() => {
          setExpandedDocumentId("");
          setExpandedPanel("");
        }}
        className="max-w-[42rem]"
      >
        {expandedDocument ? <div className="space-y-4 p-4 sm:p-5">
          <div className="border-b border-slate-200 pb-3"><p className="truncate text-sm font-medium text-slate-950">{expandedDocument.filename}</p><p className="mt-1 text-xs text-slate-600">{expandedDocument.current_version_no ? `当前版本 v${expandedDocument.current_version_no}` : "尚无可用版本"}</p></div>
          {busyId === expandedDocument.id && !versionsByDocument[expandedDocument.id] && !previewByDocument[expandedDocument.id] ? <ListSkeleton /> : null}
          {expandedPanel === "versions" && versionsByDocument[expandedDocument.id] ? (
            <VersionsPanel
              versions={versionsByDocument[expandedDocument.id]}
              canReview={canReview}
              busyId={busyId}
              onReview={(versionId, decision) => reviewVersion(expandedDocument.id, versionId, decision)}
              onPreview={async (versionId) => { await previewVersion(expandedDocument.id, versionId); }}
              onPublish={async (versionId, decision) => {
                setPublishError("");
                setPublishTarget({ documentId: expandedDocument.id, versionId, decision });
              }}
              onTrial={(versionId, query) => trialRetrieval(token, versionId, query)}
              previewEval={{
                latest: async (versionId) => (await listEvalRuns(token, kbId)).find(
                  (run) => isPreviewRun(run) && previewVersionIds(run).includes(versionId),
                ) ?? null,
                run: (versionId) => runEval(token, kbId, { preview_version_ids: [versionId], run_generation: false }),
              }}
            />
          ) : null}
          {expandedPanel === "preview" && previewByDocument[expandedDocument.id] ? (
            <PreviewPanel
              preview={previewByDocument[expandedDocument.id]}
              assets={assetsByDocument[expandedDocument.id] ?? []}
              targetChunkId={targetChunkId}
              loading={busyId === previewByDocument[expandedDocument.id].document_version_id}
              canCorrect={canReview}
              onPage={(offset) => previewPage(expandedDocument.id, offset)}
              onSubmitCorrections={(items, reason) => submitCorrections(
                expandedDocument.id,
                previewByDocument[expandedDocument.id].document_version_id,
                items,
                reason,
              )}
            />
          ) : null}
        </div> : null}
      </Drawer>

      <ApplicabilityDialog
        document={applicabilityTarget}
        candidates={items}
        busy={Boolean(applicabilityTarget && busyId === applicabilityTarget.id)}
        onClose={() => setApplicabilityTarget(null)}
        onConfirm={confirmApplicability}
      />

      <RenameDocumentDialog
        document={renameTarget}
        busy={Boolean(renameTarget && busyId === renameTarget.id)}
        onClose={() => setRenameTarget(null)}
        onConfirm={confirmRename}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        title="删除文档"
        description={deleteTarget ? <>将永久删除 <strong className="font-semibold text-slate-950">{deleteTarget.filename}</strong>、历史版本、解析片段和检索索引。此操作无法撤销。</> : null}
        confirmLabel="永久删除文档"
        busy={Boolean(deleteTarget && busyId === deleteTarget.id)}
        error={deleteError}
        onClose={() => { setDeleteError(""); setDeleteTarget(null); }}
        onConfirm={() => void confirmDelete()}
      />
      <TextInputDialog
        open={Boolean(reviewTarget)}
        title={reviewTarget?.decision === "approve" ? "批准文档版本" : "拒绝文档版本"}
        description={reviewTarget?.decision === "approve" ? "批准后该版本将提交索引。请输入批准理由。" : "拒绝该版本将阻止其进入检索。请输入拒绝理由。"}
        label="复核理由"
        placeholder="请输入理由（必填）"
        maxLength={500}
        submitLabel={reviewTarget?.decision === "approve" ? "批准" : "拒绝"}
        busy={Boolean(reviewTarget && busyId === reviewTarget.versionId)}
        error={reviewError}
        onClose={() => { setReviewError(""); setReviewTarget(null); }}
        onSubmit={(reason) => void submitReview(reason)}
      />
      <TextInputDialog
        open={Boolean(publishTarget)}
        title={publishTarget?.decision === "publish" ? "发布文档版本" : "退回文档版本"}
        description={publishTarget?.decision === "publish" ? "发布后该版本将原子替换当前版本，用户立即检索到新内容。请记录验收依据（例如通过的样例问题）。" : "退回后该版本保持已索引但不会发布，线上内容不变。请输入退回原因。"}
        label={publishTarget?.decision === "publish" ? "验收说明" : "退回原因"}
        placeholder="请输入说明（必填）"
        maxLength={500}
        submitLabel={publishTarget?.decision === "publish" ? "发布" : "退回"}
        busy={Boolean(publishTarget && busyId === publishTarget.versionId)}
        error={publishError}
        onClose={() => { setPublishError(""); setPublishTarget(null); }}
        onSubmit={(reason) => void submitPublish(reason)}
      />
      <ReparseDialog
        open={Boolean(reparseTarget)}
        filename={reparseTarget?.filename ?? ""}
        currentOptions={reparseTarget ? newestVersion(versionsByDocument[reparseTarget.id])?.processing_summary ?? null : null}
        currentCleaning={reparseTarget ? newestVersion(versionsByDocument[reparseTarget.id])?.processing_summary?.cleaning ?? null : null}
        busy={Boolean(reparseTarget && busyId === reparseTarget.id)}
        error={reparseError}
        onClose={() => { if (!(reparseTarget && busyId === reparseTarget.id)) setReparseTarget(null); }}
        onSubmit={(submission) => void submitReparse(submission)}
        onPreviewCleaning={reparseTarget && canReview ? (options) => {
          // The server previews the file and rules a re-parse of this
          // document would use, so preview and reparse cannot diverge.
          return previewCleaning(token, reparseTarget.id, options);
        } : undefined}
      />
      <Drawer open={uploadOpen} title="上传文档" onClose={() => { setUploadError(""); setUploadOpen(false); }}>
        <form onSubmit={handleUpload} className="space-y-5 p-4">
          <div onDragOver={(event) => event.preventDefault()} onDrop={(event) => { event.preventDefault(); setFile(event.dataTransfer.files?.[0] ?? null); }} className="rounded-lg border border-dashed border-slate-300 bg-slate-50 p-5 text-center">
            <p className="text-sm font-medium text-slate-900">拖放文件到这里</p>
            <p className="mt-1 text-xs leading-5 text-slate-600">支持 PDF、Word、Excel（.xlsx）、CSV、Markdown、图片和纯文本。图片需要启用视觉增强才能建立索引。</p>
            <label htmlFor="document-file" className="relative mt-4 inline-flex min-h-9 cursor-pointer items-center rounded-lg border border-slate-300 bg-white px-3 text-sm font-medium text-slate-700 hover:bg-slate-50 focus-within:outline focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-brand-600">
              <input ref={fileInputRef} id="document-file" type="file" onChange={handleFileChange} className="absolute inset-0 cursor-pointer opacity-0" accept=".pdf,.md,.markdown,.docx,.xlsx,.csv,.txt,.png,.jpg,.jpeg,.webp,text/plain,text/csv,application/pdf,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,image/png,image/jpeg,image/webp" />
              选择文件
            </label>
          </div>
          <p className="truncate text-sm text-slate-700">{file?.name ?? "尚未选择文件"}</p>
          {uploadError ? <Alert variant="error" className="[overflow-wrap:anywhere]">{uploadError}</Alert> : null}
          <Button type="submit" className="w-full" loading={uploading} disabled={!file}>上传并解析</Button>
        </form>
      </Drawer>
    </main>
  );
}

function RenameDocumentDialog({
  document,
  busy,
  onClose,
  onConfirm,
}: {
  document: Document | null;
  busy: boolean;
  onClose: () => void;
  onConfirm: (filename: string) => Promise<void>;
}) {
  const [filename, setFilename] = useState("");
  const [dialogError, setDialogError] = useState("");

  useEffect(() => {
    setFilename(document?.filename ?? "");
    setDialogError("");
  }, [document]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setDialogError("");
    try {
      await onConfirm(filename);
    } catch (error) {
      setDialogError(error instanceof Error ? error.message : "重命名失败");
    }
  }

  return (
    <ModalDialog
      open={Boolean(document)}
      busy={busy}
      labelledBy="rename-document-title"
      onClose={onClose}
    >
      <form onSubmit={submit} className="p-5 sm:p-6">
        <h2 id="rename-document-title" className="text-lg font-semibold text-slate-950">重命名文档</h2>
        <div className="mt-4">
          <Input
            label="文件名"
            value={filename}
            maxLength={512}
            autoComplete="off"
            spellCheck={false}
            autoFocus
            error={dialogError}
            onChange={(event) => setFilename(event.target.value)}
          />
        </div>
        <div className="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <Button type="button" variant="secondary" disabled={busy} onClick={onClose}>取消</Button>
          <Button
            type="submit"
            loading={busy}
            disabled={!filename.trim() || filename === document?.filename}
          >
            保存
          </Button>
        </div>
      </form>
    </ModalDialog>
  );
}
