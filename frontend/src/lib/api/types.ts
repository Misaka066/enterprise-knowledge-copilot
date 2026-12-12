export type KnowledgeBasePublishPolicy = "auto" | "review";

/** Corporate contact details redaction keeps verbatim (Q-01). */
export type RedactionAllowlist = {
  email_domains: string[];
  ip_cidrs: string[];
  phone_numbers: string[];
  service_accounts: string[];
};

export type KnowledgeBase = {
  id: string;
  workspace_id: string;
  workspace_name: string;
  name: string;
  description: string;
  embedding_model: string;
  status: string;
  publish_policy: KnowledgeBasePublishPolicy;
  document_count: number;
  current_user_permission: "read" | "write" | "owner";
  enabled_tools: Array<"retrieval_debug" | "evaluation" | "graph">;
  can_manage_members: boolean;
  /** Owners and admins only; empty for other members. */
  redaction_allowlist?: Partial<RedactionAllowlist>;
  created_at: string;
  updated_at: string;
};

export type User = {
  id: string;
  email: string;
  display_name: string;
  role: "admin" | "user";
  is_active: boolean;
  is_demo?: boolean;
  demo_session_expires_at?: string | null;
  daily_budget_override?: number | null;
};

export type UserBudget = {
  budget_date: string;
  limit: number;
  spent: number;
  reserved: number;
  carry_in_debt: number;
  remaining: number;
  ratio: number;
  state: "available" | "warning" | "exhausted" | "paused";
  reset_at: string;
};

export type UserPreferences = {
  always_show_handling: boolean;
  expires_at: string | null;
};

export type ProviderConnection = {
  id: string;
  name: string;
  kind: "openai_compatible" | "ark_multimodal" | "ollama" | "cohere" | "local_bge" | "dev";
  base_url: string;
  capabilities: Array<"llm" | "embedding" | "rerank" | "vision" | "ocr">;
  status: "untested" | "ready" | "auth_failed" | "unreachable" | "incompatible" | "timeout";
  api_key_configured: boolean;
  api_key_hint: string | null;
  credential_source: "none" | "database" | "environment";
  available_models: string[];
  discovered_models: string[];
  verified_models: string[];
  model_discovery_status: "untested" | "ready" | "unsupported" | "auth_failed" | "unreachable" | "incompatible" | "timeout";
  model_discovery_message: string | null;
  models_refreshed_at: string | null;
  catalog_provider_id: string | null;
  environment_synced: boolean;
  last_tested_at: string | null;
  last_test_message: string | null;
  is_read_only: boolean;
  created_at: string;
  updated_at: string;
  created_by_id?: string | null;
};

export type ProviderConnectionDraft = {
  name: string;
  kind: ProviderConnection["kind"];
  base_url: string;
  capabilities: ProviderConnection["capabilities"];
  catalog_provider_id?: string | null;
  api_key?: string;
};

export type ModelPriceQuote = {
  id: string;
  provider_connection_id: string;
  model: string;
  capability: ProviderConnection["capabilities"][number];
  billing_mode: "per_token" | "per_request" | "subscription";
  source_type: string;
  source_ref: string;
  source_currency: string;
  source_input_price: string | null;
  source_output_price: string | null;
  source_request_price: string | null;
  source_cache_read_price?: string | null;
  source_cache_write_price?: string | null;
  fx_rate_to_usd: string | null;
  input_price_usd: string | null;
  output_price_usd: string | null;
  request_price_usd: string | null;
  cache_read_price_usd?: string | null;
  cache_write_price_usd?: string | null;
  cost_basis: string;
  status: "candidate" | "approved" | "rejected" | "superseded";
  source_updated_at: string | null;
  approved_by: string | null;
  approved_at: string | null;
  created_at: string;
  updated_at: string;
  stale: boolean;
};

export type Permission = {
  user_id: string;
  email: string;
  display_name: string;
  role: "admin" | "user";
  level: "read" | "write" | "owner";
  can_consume_ai: boolean;
};

export type Document = {
  id: string;
  knowledge_base_id: string;
  filename: string;
  mime_type: string;
  status: string;
  current_version_id: string | null;
  current_version_no: number | null;
  /** I-07: inclusive business days (Asia/Shanghai) the rule applies; null = open. */
  effective_from?: string | null;
  effective_until?: string | null;
  supersedes_document_id?: string | null;
  applicability_note?: string;
  applicability?: DocumentApplicability | null;
  created_at: string;
  updated_at: string;
};

export type ApplicabilityStatus = "unspecified" | "effective" | "not_yet_effective" | "expired" | "superseded";

export type DocumentApplicability = {
  status: ApplicabilityStatus;
  effective_from: string | null;
  effective_until: string | null;
  superseded_by_document_id: string | null;
  note?: string;
  /** I-07: other served documents that look like versions of the same matter with no replacement link. */
  possible_conflicts?: Array<{ document_id: string; filename: string }>;
};

export type DocumentApplicabilityUpdate = Partial<{
  effective_from: string | null;
  effective_until: string | null;
  supersedes_document_id: string | null;
  applicability_note: string;
}>;

export type DocumentVersion = {
  id: string;
  document_id: string;
  version_no: number;
  size_bytes: number;
  page_count: number;
  is_current: boolean;
  parser_profile: string;
  parser_name: string;
  parse_warnings: string[];
  parse_metadata?: Record<string, unknown>;
  scan_status: string;
  scanned_at: string | null;
  quality_status: "unassessed" | "pending" | "passed" | "degraded" | "failed";
  review_status: "not_required" | "pending" | "approved" | "rejected";
  index_status: "pending" | "candidate" | "indexed" | "skipped" | "stale" | "failed";
  redaction_status: "pending" | "not_needed" | "redacted" | "review_required" | "failed";
  quality_score: number | null;
  duplicate_of_version_id: string | null;
  reviewed_by_id: string | null;
  reviewed_at: string | null;
  review_reason: string | null;
  publish_status: DocumentPublishStatus;
  published_at?: string | null;
  published_by_id?: string | null;
  publish_reason?: string | null;
  processing_summary?: DocumentProcessingSummary;
  created_at: string;
};

export type DocumentPublishStatus = "not_required" | "pending" | "published" | "rejected" | "superseded";

export type DocumentCleaningOptions = {
  remove_repeated_edges: boolean;
  keep_hashes: string[];
};

export type DocumentProcessingSummary = {
  chunking?: { max_tokens: number; overlap_tokens: number };
  cleaning?: { remove_repeated_edges: boolean; keep_count: number };
  correction_count?: number;
  derived_from_version_id?: string;
};

export type DocumentProcessingOptions = {
  chunking?: { max_tokens: number; overlap_tokens: number };
  cleaning?: DocumentCleaningOptions;
  corrections?: Array<{ content_hash: string; content: string; seq?: number | null }>;
  derived_from_version_id?: string;
};

/** Location of a block the repeated page-edge rule removed; never its text. */
export type CleaningRemovedBlock = {
  hash: string;
  page: number;
  block_index: number;
  heading_path: string;
  chars: number;
};

export type CleaningLocations = {
  policy_version?: string | null;
  removed_repeated_blocks?: number;
  removed_pages?: number[];
  protected_pages?: number[];
  removed_blocks?: CleaningRemovedBlock[];
  kept_by_owner?: string[];
  options?: Partial<DocumentCleaningOptions>;
};

export type StructureFindingCode =
  | "table_ragged_rows"
  | "table_empty_header"
  | "table_row_count_mismatch"
  | "list_numbering_gap"
  | "unbalanced_brackets"
  | "sentence_cut_off"
  | "heading_depth_jump"
  | "empty_page";

export type StructureFinding = {
  code: StructureFindingCode | string;
  block_index: number;
  page: number;
  heading_path: string;
  source_ref: string;
  char_start: number;
  char_end: number;
  detail: Record<string, unknown>;
  /** "loss": evidence of lost content (affects quality status); "hint": proofreading pointer. */
  evidence?: "loss" | "hint";
  /** seq of the chunk containing the finding's span; null for page-only findings. */
  chunk_seq?: number | null;
};

export type StructureReport = {
  policy_version?: string;
  counts?: Record<string, number>;
  truncated?: boolean;
  findings?: StructureFinding[];
};

export type CleaningPreviewBlock = CleaningRemovedBlock & {
  snippet: string;
  removed_now: boolean;
  removed_after: boolean;
  kept_by_owner: boolean;
};

export type CleaningPreview = {
  /** Version whose file was parsed (what a re-parse parses). */
  version_id: string;
  /** Version whose rules count as current (what a re-parse inherits). */
  options_version_id: string;
  document_id: string;
  parser_name: string;
  parser_profile: string;
  parser_mismatch: boolean;
  current_options: DocumentCleaningOptions;
  requested_options: DocumentCleaningOptions;
  normalized_text_hash_now: string;
  normalized_text_hash_after: string;
  changed: boolean;
  removed_now: number;
  removed_after: number;
  blocks: CleaningPreviewBlock[];
};

export type DocumentReviewResult = {
  version_id: string;
  review_status: string;
  index_status: string;
  job_id: string | null;
};

export type DocumentPublishResult = {
  version_id: string;
  document_id: string;
  publish_status: DocumentPublishStatus;
  is_current: boolean;
  document_status: string;
};

export type DocumentCorrectionResult = {
  version_id: string;
  source_version_id: string;
  job_id: string;
  version_no: number;
  corrected_chunks: number;
};

export type TrialCandidate = {
  chunk_id: string;
  document_id: string;
  document_version_id: string;
  knowledge_base_id: string;
  seq: number;
  score: number;
  rerank_score: number;
  vector_score: number;
  keyword_score: number;
  fusion_score: number;
  heading_path: string;
  page_from: number;
  page_to: number;
  snippet: string;
  block_type: string;
  source_ref: string;
  from_preview_version: boolean;
};

export type TrialRetrievalResult = {
  version_id: string;
  document_id: string;
  query: string;
  candidates: TrialCandidate[];
  preview_hits: number;
};

export type DocumentAsset = {
  id: string;
  document_id: string;
  document_version_id: string;
  knowledge_base_id: string;
  asset_type: string;
  source_ref: string;
  text: string;
  parser_name: string;
  confidence: number;
  bbox: Record<string, unknown> | number[] | null;
  metadata: Record<string, unknown>;
  content_hash: string;
  created_at: string | null;
};

export type ParsePreviewBlock = {
  chunk_id: string;
  seq: number;
  block_type: string;
  asset_id: string | null;
  heading_path: string;
  page_from: number;
  page_to: number;
  parser_name: string;
  parse_confidence: number;
  source_ref: string;
  snippet: string;
  content: string;
  content_hash: string;
  char_start: number;
  char_end: number;
  token_count: number;
  bbox?: Record<string, unknown> | number[] | null;
  corrected: boolean;
};

export type ParsePreview = {
  document_id: string;
  document_version_id: string;
  parser_profile: string;
  parser_name: string;
  warnings: string[];
  page_count: number;
  chunk_count: number;
  asset_count: number;
  parsers: string[];
  route?: ParseRouteSummary;
  blocks: ParsePreviewBlock[];
  offset: number;
  limit: number;
  has_more: boolean;
  version_no: number;
  is_current: boolean;
  index_status: string;
  review_status: string;
  publish_status: DocumentPublishStatus;
  processing_options: DocumentProcessingOptions;
  corrections: { applied?: number; unapplied?: number; applied_hashes?: string[] };
  cleaning?: CleaningLocations;
  structure?: StructureReport;
};

export type ParseRouteSummary = {
  requested_profile: string;
  selected_engine: string;
  quality_status: "passed" | "degraded" | "failed" | string;
  quality_score: number | null;
  route_reasons: string[];
  complex_pages: number[];
  critical_pages: number[];
  fallback_engine: string | null;
};

export type IngestJobStatus =
  | "pending"
  | "running"
  | "cancel_requested"
  | "completed"
  | "failed"
  | "cancelled";

export type IngestJob = {
  id: string;
  document_id: string | null;
  document_version_id: string | null;
  knowledge_base_id?: string | null;
  type: string;
  status: IngestJobStatus;
  progress: number;
  progress_seq: number;
  heartbeat_at: string | null;
  retryable: boolean;
  retry_of_id?: string | null;
  failure_kind?: string | null;
  manual_retry_allowed?: boolean;
  error: string | null;
  attempts: number;
  created_at: string;
};

/** W-05: gold evidence named by document text, which survives re-indexing. */
export type EvidenceAnchor = {
  document_id: string;
  quote: string;
  quote_sha256?: string;
  heading_path?: string;
};

export type EvalQuestion = {
  id: string;
  knowledge_base_id: string;
  question: string;
  question_type?: string;
  case_id?: string | null;
  suite_name?: string | null;
  dataset_version?: string | null;
  /** Imported suites store plain quotes; the UI writes document anchors. */
  evidence_anchors?: Array<string | EvidenceAnchor> | null;
  expected_doc_id: string | null;
  expected_chunk_ids: string[] | null;
  expected_answer: string | null;
  created_at: string;
};

export type EvalGateFailure = {
  metric: string;
  reason: string;
  actual?: number;
  minimum?: number;
  delta?: number;
  relative_increase?: number;
};

export type EvalGate = {
  status: "passed" | "failed" | "not_applicable";
  failures: EvalGateFailure[];
  thresholds?: Record<string, number>;
};

export type EvalComparison = {
  baseline_available: boolean;
  deltas: Record<string, number>;
  /** W-05: the compared run served other document versions; deltas are not a quality regression. */
  knowledge_changed?: boolean;
};

/** W-05: how many questions could be scored in a run, and why the rest could not. */
export type EvalScoringCoverage = {
  questions: number;
  scored: number;
  unscorable: number;
  unscorable_reasons: Record<string, number>;
  unannotated: number;
};

/** G-11: how one answer was produced. Ids, ranks, scores and hashes only. */
export type MessageTraceCandidate = {
  rank: number;
  chunk_id: string;
  document_id: string;
  version_id: string;
  query_ranks: Record<string, number>;
  vector_score: number | null;
  keyword_score: number | null;
  fusion_score: number | null;
  rerank_score: number | null;
  neighbor_of: string | null;
};

export type MessageTraceStage = {
  round?: number;
  name: string;
  label: string;
  start_ms: number;
  duration_ms: number;
  status: string;
  meta?: Record<string, unknown>;
};

export type MessageTraceInvocation = {
  purpose: string;
  capability: string;
  provider: string | null;
  model: string | null;
  route_id: string | null;
  attempt: number;
  status: string;
  latency_ms: number;
  ttft_ms: number | null;
  token_in: number;
  token_out: number;
  cost: number | null;
};

export type MessageTraceFailoverEvent = {
  capability: string;
  from: string;
  to: string;
  reason: string;
  offset_ms?: number;
};

export type MessageTraceBody = {
  trace_version: number;
  route: string;
  path: string;
  question: { planned: string; resolution: string | null };
  retrieval: Array<{ round: string; queries: string[]; candidates: MessageTraceCandidate[] }>;
  context: {
    packed: Array<{ citation: number; chunk_id: string; version_id: string }>;
    dropped: Array<{ chunk_id: string; reason: string }>;
  };
  verification: {
    status: string;
    reason: string;
    coverage: string | null;
    mode: string;
    degraded_reason: string | null;
    claims_total: number;
    claims_supported: number;
    claims: Array<{ sha256: string; citations: number[]; verdict: string }>;
    removed_claim_sha256: string[];
    cited_chunk_ids: string[];
  };
  calls: {
    model_calls: number | null;
    call_limit: number | null;
    by_purpose: Record<string, number>;
    corrections: number;
  };
  total_latency_ms?: number;
  ttft_ms?: number | null;
  stages?: MessageTraceStage[];
  invocations?: MessageTraceInvocation[];
  failover_count?: number;
  failover_events?: MessageTraceFailoverEvent[];
};

export type MessageTrace = {
  message_id: string;
  trace_version: number;
  trace: MessageTraceBody;
  created_at: string;
  expires_at: string;
};

export type EvalRun = {
  id: string;
  knowledge_base_id: string;
  config: Record<string, unknown> | null;
  recall_at_k: number | null;
  hit_at_k: number | null;
  ndcg_at_k: number | null;
  mrr: number | null;
  citation_accuracy: number | null;
  faithfulness: number | null;
  avg_latency_ms: number | null;
  total_cost: number | null;
  detail: Record<string, unknown> | null;
  status: string;
  suite_name: string;
  dataset_version: string;
  dataset_hash: string | null;
  candidate_provider: string | null;
  candidate_model: string | null;
  judge_provider: string | null;
  judge_model: string | null;
  metrics: Record<string, number | null> | null;
  comparison: EvalComparison | null;
  gate: EvalGate | null;
  baseline_run_id: string | null;
  failure_reason: string | null;
  answer_correctness: number | null;
  tool_selection_accuracy: number | null;
  approval_safety_rate: number | null;
  p50_latency_ms: number | null;
  p95_latency_ms: number | null;
  p99_latency_ms: number | null;
  created_at: string;
};

export type AgentStep = {
  id: string;
  sequence: number;
  tool_name: string;
  status: string;
  arguments: Record<string, unknown>;
  result: Record<string, unknown>;
  error: string | null;
  duration_ms?: number | null;
};

export type Approval = {
  id: string;
  agent_step_id: string;
  requester_id: string;
  approver_id: string | null;
  self_approval: boolean;
  expires_at: string | null;
  status: "pending" | "approved" | "rejected" | "failed" | "cancelled" | "expired";
  decided_by: string | null;
  decided_at: string | null;
  created_at: string;
};

export type AgentRun = {
  id: string;
  knowledge_base_id: string;
  workspace_id: string;
  user_id: string;
  source_conversation_id: string | null;
  execution_mode: "normal" | "simulated";
  simulated: boolean;
  routing_mode: "auto" | "answer" | "task" | "explicit";
  routing_reason: string;
  input: string;
  status: "pending" | "planning" | "running" | "awaiting_approval" | "completed" | "denied" | "failed" | "cancelled";
  trace_id: string;
  result: Record<string, unknown>;
  error: string | null;
  model_cost: number;
  created_at: string;
  updated_at: string;
  total_duration_ms?: number | null;
  steps: AgentStep[];
  approvals: Approval[];
};

export type AgentRunSummary = Pick<
  AgentRun,
  | "id"
  | "knowledge_base_id"
  | "workspace_id"
  | "source_conversation_id"
  | "execution_mode"
  | "simulated"
  | "input"
  | "status"
  | "trace_id"
  | "error"
  | "model_cost"
  | "created_at"
  | "updated_at"
> & {
  pending_approval: boolean;
  pending_approval_id: string | null;
  pending_approval_tool: string | null;
  pending_approval_expires_at: string | null;
};

export type AuditLog = {
  id: string;
  actor_id: string;
  action: string;
  resource_type: string;
  resource_id: string | null;
  metadata: Record<string, unknown>;
  created_at: string;
};

export type AgentRunStreamEvent =
  | AssistantClarificationEvent
  | { type: "run_started"; run_id: string; trace_id: string; status: AgentRun["status"] }
  | { type: "budget_degraded"; budget: { state: string } }
  | {
      type: "plan";
      steps: Array<{
        id: string;
        sequence: number;
        tool: string;
        status: string;
        arguments: Record<string, unknown>;
      }>;
    }
  | { type: "step_completed"; step: { id: string; sequence: number; tool: string; status: string } }
  | { type: "delta"; run_id: string; step_id: string; delta: string; provisional: boolean }
  | { type: "correction_start"; run_id: string; step_id: string; reason: string }
  | { type: "approval_required"; approval: { id: string; agent_step_id: string; tool: string } }
  | { type: "error"; code: string; message: string }
  | { type: "done"; run_id: string; status: AgentRun["status"] };

export type FallbackRoute = {
  connection_id: string;
  model: string;
};

export type AppSettings = {
  llm_provider: string;
  llm_base_url: string;
  llm_api_key_set: boolean;
  llm_model: string;
  llm_max_output_tokens: number;
  llm_connection_id: string | null;
  llm_fallback_routes?: FallbackRoute[];
  llm_pricing_mode: "catalog" | "custom";
  llm_input_cost_per_million: number;
  llm_output_cost_per_million: number;
  router_provider?: "" | "dev" | "openai" | "ollama";
  router_base_url?: string;
  router_api_key_set?: boolean;
  router_model?: string;
  embedding_provider: string;
  embedding_base_url: string;
  embedding_api_key_set: boolean;
  embedding_model: string;
  embedding_connection_id: string | null;
  embedding_dim: number;
  vector_top_k: number;
  keyword_top_k: number;
  rrf_k: number;
  rerank_top_k: number;
  rerank_pool_size?: number;
  fts_index_mode?: "legacy_contextual" | "weighted_clean";
  keyword_search_mode?: "legacy_ts_rank" | "bm25_section";
  keyword_section_weight?: number;
  enable_lexical_anchor_expansion?: boolean;
  rerank_provider: "none" | "dev" | "api" | "cohere" | "openai" | "local_bge";
  rerank_base_url: string;
  rerank_api_key_set: boolean;
  rerank_model: string;
  rerank_connection_id: string | null;
  rerank_fallback_routes?: FallbackRoute[];
  enable_query_rewrite: boolean;
  enable_verifier: boolean;
  enable_llm_contextualizer: boolean;
  enable_agentic: boolean;
  enable_graphrag: boolean;
  graph_auto_build: boolean;
  enable_regenerate: boolean;
  parser_profile: "auto" | "fast" | "balanced" | "high_accuracy" | "mineru_pipeline" | "mineru_vlm";
  vision_provider: string;
  ocr_provider: string;
  vision_connection_id: string | null;
  ocr_connection_id: string | null;
  enable_vision_fallback: boolean;
  max_vision_calls_per_document: number;
  max_generation_context_chunks: number;
  /** Same-section neighbour chunks added next to the strongest hits; 0 = off. */
  neighbor_expansion_chunks: number;
  max_daily_model_cost: number;
  budget_date: string;
  daily_model_cost_spent: number;
  daily_model_cost_reserved: number;
  daily_model_cost_remaining: number;
  assistant_entry_mode: "auto" | "explicit";
  /** Platform default, merged with each knowledge base's own allowlist. */
  redaction_allowlist: RedactionAllowlist;
};

export type AppSettingsUpdate = Partial<
  Omit<
    AppSettings,
    | "llm_api_key_set"
    | "router_api_key_set"
    | "embedding_api_key_set"
    | "rerank_api_key_set"
    | "embedding_dim"
    | "budget_date"
    | "daily_model_cost_spent"
    | "daily_model_cost_reserved"
    | "daily_model_cost_remaining"
  >
>;

export type Candidate = {
  chunk_id: string;
  document_id: string;
  document_version_id: string;
  knowledge_base_id: string;
  seq: number;
  score: number;
  rerank_score: number;
  vector_score: number;
  keyword_score: number;
  fusion_score: number;
  heading_path: string;
  page_from: number;
  page_to: number;
  snippet: string;
  block_type: string;
  asset_id: string | null;
  source_ref: string;
  parser_name: string;
  parse_confidence: number;
  bbox: Record<string, unknown> | null;
  /** Set when the chunk was added as the same-section neighbour of that hit. */
  neighbor_of?: string | null;
};

export type Citation = {
  citation_index?: number | null;
  order_verified?: boolean;
  id?: string;
  chunk_id: string | null;
  source_available: boolean;
  chunk_seq: number;
  document_id: string;
  filename: string;
  version_no: number;
  source_ref: string;
  score: number;
  rerank_score: number;
  snippet: string;
  page: number;
  heading_path: string;
  knowledge_base_id: string;
  knowledge_base_name: string;
  /** U-02: current = still served; outdated = document moved to a newer version; deleted = only the snapshot remains. */
  version_status?: "current" | "outdated" | "deleted";
  current_version_no?: number | null;
  applicability?: DocumentApplicability | null;
  /** I-07: other documents cited by the same answer that look like versions of the same matter. */
  possible_conflict_document_ids?: string[];
};

export type CitationContextBlock = {
  chunk_id: string;
  seq: number;
  block_type: string;
  heading_path: string;
  page_from: number;
  page_to: number;
  source_ref: string;
  content: string;
  cited: boolean;
};

export type CitationContext = {
  citation_id: string;
  message_id: string;
  document_id: string;
  document_version_id: string | null;
  filename: string;
  version_no: number;
  knowledge_base_id: string;
  knowledge_base_name: string;
  heading_path: string;
  page: number;
  source_ref: string;
  snapshot: string;
  version_status: "current" | "outdated" | "deleted";
  current_version_no: number | null;
  applicability: DocumentApplicability | null;
  context_available: boolean;
  unavailable_reason: "" | "source_deleted" | "historical_version";
  blocks: CitationContextBlock[];
  more_before: boolean;
  more_after: boolean;
  can_open_preview: boolean;
  can_download_original: boolean;
};

export type AssistantHandling = "auto" | "answer" | "task";
export type ClarificationKind = "action_or_advice" | "missing_target" | "missing_action" | "unsupported" | "missing_entity";
/** ``input`` replaces the turn's text (a read-only follow-up the server proposed). */
export type ClarificationOption = { handling: "answer" | "task"; label: string; input?: string };
export type ChatEventMeta = {
  event_id?: string;
  turn_id?: string;
  sequence?: number;
};

export type ChatPhase =
  | "retrieving"
  | "drafting"
  | "regenerating"
  | "generating"
  | "verifying"
  | "no_context"
  | "context_packed"
  | "budget_degraded"
  | "budget_circuit"
  | "stream_degraded";

export type ChatDeltaEvent = ChatEventMeta & {
  type: "delta";
  delta: string;
  provisional?: boolean;
};

export type ChatVerificationEvent = ChatEventMeta & {
  type: "verification";
  supported: boolean;
  status: "supported" | "partial" | "unsupported";
  reason: string;
  coverage: "complete" | "partial" | "not_answered" | null;
  confidence: number;
};

export type ChatCorrectionStartEvent = ChatEventMeta & {
  type: "correction_start";
  reason: string;
};

export type AssistantClarificationEvent = ChatEventMeta & {
  type: "clarification_required";
  kind?: ClarificationKind;
  message: string;
  needs?: "ticket_key" | "entity_name";
  ticket_key?: string;
  options: ClarificationOption[];
};

export type AssistantTurnEvent = ChatEventMeta & (
  | {
      type: "route_decided";
      route: "answer" | "task" | "clarify" | "cancelled";
      reason: string;
      handling: AssistantHandling;
      task_kind?: "none" | "ticket_lookup" | "ticket_write";
      confidence?: number;
      fallback?: boolean;
      /** U-01: the ticket a follow-up was understood to mean (object only). */
      resolved_ticket_key?: string | null;
    }
  | AssistantClarificationEvent
  | { type: "clarification_cancelled"; message: string }
  | { type: "scope_required"; message: string; knowledge_bases?: Array<{ id: string; name: string }> }
  | { type: "permission_denied"; code: string; message: string; fallback_handling?: "answer" }
  | ChatDeltaEvent
  | ChatStartedEvent
  | ChatStatusEvent
  | ChatPhaseEvent
  | ChatVerificationEvent
  | ChatCorrectionStartEvent
  | ChatErrorEvent
  | ChatDoneEvent
  | AgentRunStreamEvent
  | { type: "user_budget_exhausted" | "user_budget_overdraft_exhausted"; code: string; message: string }
);

export type Message = {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  message_kind: "chat" | "task";
  agent_run_id: string | null;
  content: string;
  token_in: number;
  token_out: number;
  cost: number;
  latency_ms: number;
  confidence: number | null;
  verification_status?: "supported" | "partial" | "unsupported" | null;
  verification_reason?: string | null;
  verification_mode?: "llm_batch" | "dev_rules" | "citation_only" | "not_run" | null;
  created_at: string;
  citations: Citation[];
  // Reporter's view of the intake case for this turn (O-02): status and the
  // handler's reply only.
  feedback_case?: FeedbackCaseReporterView | null;
};

export type FeedbackCaseStatus =
  | "open"
  | "triaged"
  | "in_progress"
  | "fixed"
  | "regression_failed"
  | "resolved"
  | "dismissed";
export type FeedbackCaseCategory =
  | ""
  | "missing_knowledge"
  | "wrong_answer"
  | "retrieval_miss"
  | "wrong_refusal"
  | "system_failure"
  | "other";
export type RegressionStatus = "not_run" | "pending" | "passed" | "failed";

export type RegressionQuestionSource = "original" | "standalone" | "manual" | "needs_completion";
export type FixChangedReason = "superseded" | "applicability_changed" | "deleted";

export type FeedbackCaseReporterView = {
  id: string;
  status: FeedbackCaseStatus;
  user_visible_reply: string;
  replied_at: string | null;
  updated_at: string;
};

export type FeedbackCaseCitation = {
  document_id: string | null;
  document_version_id: string | null;
  knowledge_base_id: string | null;
  chunk_id: string | null;
  filename: string;
  version_no: number;
  page: number;
  heading_path: string;
  source_ref: string;
  chunk_seq: number;
};

export type FeedbackCase = {
  id: string;
  workspace_id: string;
  knowledge_base_id: string | null;
  scope_knowledge_base_ids: string[];
  conversation_id: string | null;
  message_id: string | null;
  reporter_id: string | null;
  // quality_sample: opened by online sampling (Q-12); no reporter, no feedback row.
  source_kind: "issue_report" | "not_useful_rating" | "quality_sample";
  reporter_reason: string;
  reporter_comment: string;
  question_text: string;
  // What a regression re-asks; a follow-up waits as needs_completion until a
  // handler writes the standalone question.
  regression_question: string;
  regression_question_source: RegressionQuestionSource;
  answer_text: string;
  verification_status: string | null;
  verification_reason: string | null;
  citations: FeedbackCaseCitation[];
  status: FeedbackCaseStatus;
  category: FeedbackCaseCategory;
  assignee_id: string | null;
  linked_document_version_id: string | null;
  // The fix is this document at linked_min_version_no or later.
  linked_document_id: string | null;
  linked_min_version_no: number | null;
  fix_changed_at: string | null;
  fix_changed_reason: FixChangedReason | null;
  linked_eval_question_id: string | null;
  linked_eval_knowledge_base_id?: string | null;
  linked_document_knowledge_base_id?: string | null;
  regression_status: RegressionStatus;
  regression_detail: Record<string, unknown> | null;
  regression_at: string | null;
  handler_note: string;
  user_visible_reply: string;
  replied_at: string | null;
  resolved_at: string | null;
  created_at: string;
  updated_at: string;
  viewer_role: "handler" | "kb_owner";
};

export type FeedbackCaseUpdate = {
  category?: FeedbackCaseCategory;
  assignee_id?: string | null;
  linked_document_version_id?: string | null;
  regression_question?: string;
  handler_note?: string;
  user_visible_reply?: string;
};

export type FeedbackCaseTransition = {
  status: FeedbackCaseStatus;
  reason?: string;
  user_visible_reply?: string;
};

export type FeedbackRating = "useful" | "not_useful";
export type IssueReportReason = "wrong_refusal" | "missing_knowledge" | "partial_answer" | "system_error";
export type MessageFeedback =
  | { kind?: "answer_rating"; rating: FeedbackRating; comment?: string }
  | { kind: "issue_report"; reason: IssueReportReason; comment?: string };
export type FeedbackPayload = MessageFeedback & { message_id: string };

export type Feedback = {
  id: string;
  message_id: string;
  user_id: string;
  kind: "answer_rating" | "issue_report";
  rating: FeedbackRating | null;
  reason: IssueReportReason | "";
  comment: string;
  created_at: string;
  case?: FeedbackCaseReporterView | null;
};

export type Conversation = {
  id: string;
  knowledge_base_id: string | null;
  workspace_id: string;
  knowledge_bases: Array<{ id: string; name: string }>;
  user_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  messages: Message[];
};

export type TimelineItem =
  | { kind: "conversation"; id: string; title: string; updated_at: string; conversation: Conversation }
  | { kind: "agent"; id: string; title: string; updated_at: string; run: AgentRunSummary };

export type ChatDoneEvent = ChatEventMeta & {
  type: "done";
  message_id: string;
  conversation_id: string;
  citations: Citation[];
  confidence?: number | null;
  verification_status?: "supported" | "partial" | "unsupported" | null;
  verification_reason?: string | null;
  verification_mode?: "llm_batch" | "dev_rules" | "citation_only" | "not_run" | null;
  trace_id?: string | null;
  route?: string | null;
  tool_calls?: Array<Record<string, unknown>>;
  execution?: ChatExecutionSummary;
};

export type ChatStartedEvent = ChatEventMeta & {
  type: "started";
  conversation_id: string;
  user_message_id: string;
};

export type ChatExecutionSummary = {
  policy: "balanced-v1";
  path: "direct" | "history_planned" | "memory_planned" | "complex_planned" | "corrected" | "partial" | "refused";
  model_calls: number;
  call_limit: number;
  calls_by_purpose: Record<string, number>;
  cost: number | null;
  currency: string | null;
  cost_basis: string | null;
  latency_ms: number;
  corrections: number;
  verification_mode: "llm_batch" | "dev_rules" | "citation_only" | "not_run";
  claims_total: number;
  claims_supported: number;
  coverage: "complete" | "partial" | "not_answered" | null;
  degraded_reason: string | null;
};

export type ChatContextPreview = {
  evidence_filenames?: string[];
  evidence_kept?: number;
  [key: string]: unknown;
};

export type ChatPhaseEvent = ChatEventMeta & {
  type: "phase";
  stage: ChatPhase;
  context?: ChatContextPreview;
};

export type ChatStatusEvent = ChatEventMeta & {
  type: "status";
  stage: ChatPhase;
  context?: ChatContextPreview;
};

export type ChatErrorEvent = ChatEventMeta & {
  type: "error";
  code:
    | "model_budget_exhausted"
    | "workspace_budget_circuit_open"
    | "conversation_scope_access_changed"
    | "stream_resume_unavailable";
  message: string;
  budget_date?: string;
};

export type Memory = {
  id: string;
  scope: "global_private" | "workspace_shared";
  workspace_id: string | null;
  memory_type: string;
  memory_key: string;
  value: string;
  confidence: number;
  status: string;
  source_message_id: string | null;
  source_agent_run_id: string | null;
  expires_at: string | null;
  created_at: string;
  metadata?: {
    version?: number;
    entity_kind?: string;
    entity?: string;
    attribute?: string;
    confirmed?: boolean;
    scope_kind?: "global" | "conditional" | "temporary" | string;
    condition_label?: string | null;
    condition_specificity?: number;
    excluded_conditions?: string[];
    evidence_quote?: string | null;
    effective_from?: string | null;
    stale_warning?: string | null;
  };
};

export type Workspace = {
  id: string;
  name: string;
  owner_id: string;
  workspace_type: "personal" | "team" | "legacy";
  created_at: string;
  current_user_role: "owner" | "admin" | "member" | "viewer" | "platform_admin";
};

export type WorkspaceMember = {
  user_id: string;
  email: string;
  display_name: string;
  role: "owner" | "admin" | "member" | "viewer";
};

export type MetricRatio = {
  numerator: number;
  denominator: number;
  // null when nothing was measured; never shown as 0%.
  rate: number | null;
};

export type ExperienceMetrics = {
  workspace_id: string;
  window: { date_from: string | null; date_to: string | null };
  question_count: number;
  verified_answer_rate: MetricRatio;
  no_context: MetricRatio;
  helpful: MetricRatio;
  feedback_coverage: { answers: number; ratings: number; reports: number; covered: number; rate: number | null };
  resolution: {
    answers: number;
    resolved: number;
    reported_unresolved: number;
    dismissed: number;
    rated_useful: number;
    rated_not_useful: number;
    unknown: number;
  };
  agent_execution_success: MetricRatio;
  business_outcome: { runs: number; completed_runs: number; confirmed_resolved: number; open: number; unknown: number };
  median_latency_ms: number;
  pending_approval_count: number;
};

export type WorkspaceAiPolicy = {
  workspace_id: string;
  daily_budget: number;
  soft_threshold_percent: number;
  hard_threshold_percent: number;
  primary_provider: string;
  primary_model: string;
  fallback_provider: string;
  fallback_model: string;
  primary_connection_id: string | null;
  fallback_connection_id: string | null;
  max_prompt_tokens: number;
  max_output_tokens: number;
  override_until: string | null;
  override_reason: string | null;
};
