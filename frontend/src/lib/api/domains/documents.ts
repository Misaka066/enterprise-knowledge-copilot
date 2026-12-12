import type {
  CleaningPreview,
  Document,
  DocumentApplicabilityUpdate,
  DocumentAsset,
  DocumentCorrectionResult,
  DocumentPublishResult,
  DocumentReviewResult,
  DocumentVersion,
  IngestJob,
  ParsePreview,
  TrialRetrievalResult,
} from "../types";
import {
  apiDelete,
  apiGet,
  apiPatch,
  apiPost,
  createIdempotencyKey,
  requestJson,
  requestMultipart,
} from "../transport";

export async function listDocuments(token: string, kbId: string): Promise<Document[]> {
  return apiGet<Document[]>(`/knowledge-bases/${kbId}/documents`, token);
}

export async function uploadDocument(
  token: string,
  kbId: string,
  file: File,
): Promise<Document> {
  const formData = new FormData();
  formData.append("file", file);
  return requestMultipart<Document>(`/knowledge-bases/${kbId}/documents`, formData, { token });
}

export async function listDocumentVersions(
  token: string,
  documentId: string,
): Promise<DocumentVersion[]> {
  return apiGet<DocumentVersion[]>(`/documents/${documentId}/versions`, token);
}

export async function listDocumentReviewQueue(
  token: string,
  kbId: string,
): Promise<DocumentVersion[]> {
  return apiGet<DocumentVersion[]>(
    `/knowledge-bases/${kbId}/document-review-queue`,
    token,
  );
}

export async function renameDocument(
  token: string,
  documentId: string,
  filename: string,
): Promise<Document> {
  return apiPatch<Document>(`/documents/${documentId}`, { filename }, token);
}

/** I-07: owner-only. Only the fields present change; null clears a bound or link. */
export async function updateDocumentApplicability(
  token: string,
  documentId: string,
  payload: DocumentApplicabilityUpdate,
): Promise<Document> {
  return apiPatch<Document>(`/documents/${documentId}/applicability`, payload, token);
}

export function retryJob(token: string, jobId: string): Promise<IngestJob> {
  return apiPost<IngestJob>(`/jobs/${jobId}/retry`, {}, token);
}

export async function reindexDocument(token: string, documentId: string): Promise<IngestJob> {
  return apiPost<IngestJob>(`/documents/${documentId}/reindex`, {}, token);
}

export type ParserProfile = "auto" | "fast" | "balanced" | "high_accuracy" | "mineru_pipeline" | "mineru_vlm";

export type ReparseOptions = {
  chunkMaxTokens?: number;
  chunkOverlapTokens?: number;
  removeRepeatedEdges?: boolean;
  keepHashes?: string[];
};

export async function reparseDocument(
  token: string,
  documentId: string,
  parserProfile: ParserProfile,
  options: ReparseOptions = {},
): Promise<IngestJob> {
  const payload: Record<string, unknown> = { parser_profile: parserProfile };
  if (options.chunkMaxTokens != null) payload.chunk_max_tokens = options.chunkMaxTokens;
  if (options.chunkOverlapTokens != null) payload.chunk_overlap_tokens = options.chunkOverlapTokens;
  if (options.removeRepeatedEdges != null) payload.remove_repeated_edges = options.removeRepeatedEdges;
  if (options.keepHashes != null) payload.keep_hashes = options.keepHashes;
  return apiPost<IngestJob>(`/documents/${documentId}/reparse`, payload, token);
}

export type CleaningPreviewOptions = {
  removeRepeatedEdges?: boolean;
  keepHashes?: string[];
  /** Native profile to preview with; the server falls back to the version's own. */
  parserProfile?: ParserProfile;
};

const NATIVE_PREVIEW_PROFILES: ReadonlySet<string> = new Set(["fast", "balanced", "high_accuracy"]);

/**
 * Owner-only: what the page-edge rule removes now vs. under the requested
 * options, for the file and rules a re-parse of this document would use.
 * Omitted fields keep the document's current rules.
 */
export async function previewCleaning(
  token: string,
  documentId: string,
  options: CleaningPreviewOptions = {},
): Promise<CleaningPreview> {
  const payload: Record<string, unknown> = {};
  if (options.removeRepeatedEdges != null) payload.remove_repeated_edges = options.removeRepeatedEdges;
  if (options.keepHashes != null) payload.keep_hashes = options.keepHashes;
  // Only native profiles can be previewed; auto/MinerU let the server decide.
  if (options.parserProfile && NATIVE_PREVIEW_PROFILES.has(options.parserProfile)) payload.parser_profile = options.parserProfile;
  return apiPost<CleaningPreview>(`/documents/${documentId}/cleaning-preview`, payload, token);
}

export async function listDocumentAssets(
  token: string,
  documentId: string,
): Promise<DocumentAsset[]> {
  return apiGet<DocumentAsset[]>(`/documents/${documentId}/assets`, token);
}

export type ParsePreviewOptions = {
  chunkId?: string;
  versionId?: string;
  offset?: number;
  limit?: number;
};

function parsePreviewQuery(options: ParsePreviewOptions): string {
  const params = new URLSearchParams();
  if (options.chunkId) params.set("chunk_id", options.chunkId);
  if (options.versionId) params.set("version_id", options.versionId);
  if (options.offset != null) params.set("offset", String(options.offset));
  if (options.limit != null) params.set("limit", String(options.limit));
  const query = params.toString();
  return query ? `?${query}` : "";
}

export async function getParsePreview(
  token: string,
  documentId: string,
  options: ParsePreviewOptions | string = {},
): Promise<ParsePreview> {
  const resolved = typeof options === "string" ? { chunkId: options } : options;
  return apiGet<ParsePreview>(
    `/documents/${documentId}/parse-preview${parsePreviewQuery(resolved)}`,
    token,
  );
}

export async function publishDocumentVersion(
  token: string,
  versionId: string,
  decision: "publish" | "reject",
  reason: string,
): Promise<DocumentPublishResult> {
  return requestJson<DocumentPublishResult>(
    "POST",
    `/document-versions/${versionId}/publish`,
    { decision, reason },
    { token, idempotencyKey: createIdempotencyKey() },
  );
}

export async function trialRetrieval(
  token: string,
  versionId: string,
  query: string,
  topK?: number,
): Promise<TrialRetrievalResult> {
  const payload: Record<string, unknown> = { query };
  if (topK != null) payload.top_k = topK;
  return apiPost<TrialRetrievalResult>(
    `/document-versions/${versionId}/trial-retrieval`,
    payload,
    token,
  );
}

export async function submitDocumentCorrections(
  token: string,
  documentId: string,
  versionId: string,
  items: Array<{ chunk_id: string; content: string }>,
  reason: string,
): Promise<DocumentCorrectionResult> {
  return apiPost<DocumentCorrectionResult>(
    `/documents/${documentId}/corrections`,
    { version_id: versionId, reason, items },
    token,
  );
}

export async function reviewDocumentVersion(
  token: string,
  versionId: string,
  decision: "approve" | "reject",
  reason: string,
): Promise<DocumentReviewResult> {
  return requestJson<DocumentReviewResult>(
    "POST",
    `/document-versions/${versionId}/review`,
    { decision, reason },
    { token, idempotencyKey: createIdempotencyKey() },
  );
}

export async function deleteDocument(token: string, documentId: string): Promise<void> {
  return apiDelete(`/documents/${documentId}`, token);
}

export type JobListOptions = {
  status?: string;
  documentId?: string;
  latestPerDocument?: boolean;
  limit?: number;
  offset?: number;
};

export async function listJobs(
  token: string,
  kbId: string,
  options: JobListOptions = {},
): Promise<IngestJob[]> {
  const params = new URLSearchParams();
  if (options.status) params.set("status", options.status);
  if (options.documentId) params.set("document_id", options.documentId);
  if (options.latestPerDocument) params.set("latest_per_document", "true");
  if (options.limit != null) params.set("limit", String(options.limit));
  if (options.offset != null) params.set("offset", String(options.offset));
  const query = params.toString();
  return apiGet<IngestJob[]>(
    `/knowledge-bases/${kbId}/jobs${query ? `?${query}` : ""}`,
    token,
  );
}

export async function cancelJob(token: string, jobId: string): Promise<IngestJob> {
  return apiPost<IngestJob>(`/jobs/${jobId}/cancel`, {}, token);
}

export type GraphStats = {
  knowledge_base_id: string;
  entities: number;
  relations: number;
};

export async function getGraphStats(token: string, kbId: string): Promise<GraphStats> {
  return apiGet<GraphStats>(`/knowledge-bases/${kbId}/graph`, token);
}

export async function buildGraph(
  token: string,
  kbId: string,
): Promise<{ status: string; knowledge_base_id: string; job_id?: string }> {
  return apiPost(`/knowledge-bases/${kbId}/graph/build`, {}, token);
}
