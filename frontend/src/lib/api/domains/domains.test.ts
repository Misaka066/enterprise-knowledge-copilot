import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cancelChatTurn,
  ChatStreamResumeUnavailableError,
  getCitationContext,
  streamChat,
} from "./chat";
import { cancelAssistantTurn, streamAssistantTurn } from "./assistant";
import { listAgentRuns } from "./agent-runs";
import { login, logout } from "./auth";
import {
  createWorkspace,
  removeWorkspaceMember,
  updateWorkspacePolicy,
  upsertWorkspaceMember,
} from "./workspaces";
import {
  cancelJob,
  getParsePreview,
  previewCleaning,
  publishDocumentVersion,
  renameDocument,
  reparseDocument,
  updateDocumentApplicability,
  reviewDocumentVersion,
  submitDocumentCorrections,
  trialRetrieval,
} from "./documents";
import { deleteKnowledgeBase, reparseAllDocuments, updateKnowledgeBase } from "./knowledge-bases";
import {
  createFeedbackCaseEvalQuestion,
  getFeedbackCaseTrace,
  listFeedbackCases,
  runFeedbackCaseRegression,
  transitionFeedbackCase,
  updateFeedbackCase,
} from "./feedback-cases";
import { runEval, updateEvalQuestion } from "./eval";
import { clearStoredToken, getStoredToken } from "../transport";

describe("API domain adapters", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    clearStoredToken();
    document.cookie = "ekc_csrf=; Max-Age=0; path=/";
  });

  it("uses the cookie login and logout contract without storing a bearer token", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const path = String(input);
      return new Response(
        JSON.stringify(path.endsWith("/auth/logout") ? { ok: true } : { access_token: "must-not-store" }),
        { status: 200 },
      );
    });

    await login("user@example.com", "password");
    expect(getStoredToken()).toBe("cookie-session");
    expect(window.localStorage.getItem("ekc_token")).toBeNull();
    const loginInit = fetchMock.mock.calls[0][1] as RequestInit;
    expect(loginInit.credentials).toBe("include");
    expect(loginInit.headers).not.toHaveProperty("Authorization");

    document.cookie = "ekc_csrf=csrf-token; path=/";
    await logout();
    const logoutInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect(logoutInit.credentials).toBe("include");
    expect(logoutInit.headers).toMatchObject({ "X-CSRF-Token": "csrf-token" });
  });

  it("constructs query parameters without exposing transport details", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response("[]", { status: 200 }),
    );
    await listAgentRuns("token", { knowledgeBaseId: "kb 1", status: "running", limit: 5 });
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://127.0.0.1:8000/api/v1/agent-runs?knowledge_base_id=kb+1&status=running&limit=5",
    );
  });

  it("creates a workspace with only its name", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "workspace", name: "市场团队" }), { status: 201 }),
    );
    await createWorkspace("token", "市场团队");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/workspaces");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ name: "市场团队" });
  });

  it("upserts a workspace member by email and removes by user id", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ user_id: "user", role: "member" }), { status: 200 }),
    );
    await upsertWorkspaceMember("token", "workspace", { email: "member@example.com", role: "member" });
    const putInit = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/workspaces/workspace/members");
    expect(putInit.method).toBe("PUT");
    expect(JSON.parse(String(putInit.body))).toEqual({ email: "member@example.com", role: "member" });

    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await removeWorkspaceMember("token", "workspace", "user");
    const deleteInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect(fetchMock.mock.calls[1][0]).toContain("/workspaces/workspace/members/user");
    expect(deleteInit.method).toBe("DELETE");
  });

  it("sends only the explicit workspace policy payload", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ workspace_id: "workspace" }), { status: 200 }),
    );
    await updateWorkspacePolicy("token", "workspace", { max_output_tokens: 4096 });
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/workspaces/workspace/ai-policy");
    expect(JSON.parse(String(init.body))).toEqual({ max_output_tokens: 4096 });
  });

  it("updates and deletes a knowledge base through the domain adapter", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "kb", status: "archived" }), { status: 200 }),
    );
    await updateKnowledgeBase("token", "kb", { status: "archived" });
    const patchInit = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/knowledge-bases/kb");
    expect(patchInit.method).toBe("PATCH");
    expect(JSON.parse(String(patchInit.body))).toEqual({ status: "archived" });

    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await deleteKnowledgeBase("token", "kb");
    const deleteInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect(fetchMock.mock.calls[1][0]).toContain("/knowledge-bases/kb");
    expect(deleteInit.method).toBe("DELETE");
  });

  it("saves a redaction allowlist and re-parses every document of a knowledge base", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "kb" }), { status: 200 }),
    );
    const allowlist = { email_domains: ["corp.example.com"], ip_cidrs: [], phone_numbers: [], service_accounts: [] };
    await updateKnowledgeBase("token", "kb", { redaction_allowlist: allowlist });
    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({ redaction_allowlist: allowlist });

    fetchMock.mockResolvedValue(new Response(JSON.stringify({ queued: 2, skipped: 0, job_ids: ["j1", "j2"] }), { status: 200 }));
    await expect(reparseAllDocuments("token", "kb")).resolves.toEqual({ queued: 2, skipped: 0, job_ids: ["j1", "j2"] });
    expect(fetchMock.mock.calls[1][0]).toContain("/knowledge-bases/kb/reparse-all");
    expect((fetchMock.mock.calls[1][1] as RequestInit).method).toBe("POST");
  });

  it("renames a document with a PATCH payload", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "document", filename: "企业制度.md" }), { status: 200 }),
    );

    await renameDocument("token", "document", "企业制度.md");

    expect(fetchMock.mock.calls[0][0]).toContain("/documents/document");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(String(init.body))).toEqual({ filename: "企业制度.md" });
  });

  it("sets document applicability with a PATCH of only the given fields", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "document" }), { status: 200 }),
    );

    await updateDocumentApplicability("token", "document", { effective_until: null });

    expect(fetchMock.mock.calls[0][0]).toContain("/documents/document/applicability");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(String(init.body))).toEqual({ effective_until: null });
  });

  it("loads a citation's context with its window", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ citation_id: "c1" }), { status: 200 }),
    );

    await getCitationContext("token", "c1", 3);

    expect(fetchMock.mock.calls[0][0]).toContain("/citations/c1/context?window=3");
  });

  it("passes the document review idempotency key through the JSON transport", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          version_id: "version",
          review_status: "approved",
          index_status: "pending",
          job_id: null,
        }),
        { status: 200 },
      ),
    );

    await reviewDocumentVersion("token", "version", "approve", "looks good");

    expect(fetchMock.mock.calls[0][0]).toContain("/document-versions/version/review");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(JSON.parse(String(init.body))).toEqual({
      decision: "approve",
      reason: "looks good",
    });
    expect(init.headers).toMatchObject({
      "Content-Type": "application/json",
      "Idempotency-Key": expect.any(String),
    });
  });

  it("pages the parse preview and locates a chunk without a legacy positional argument", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ blocks: [] }), { status: 200 }),
    );

    await getParsePreview("token", "document", { versionId: "v2", offset: 100, limit: 50 });
    await getParsePreview("token", "document", "chunk 1");

    expect(fetchMock.mock.calls[0][0]).toContain(
      "/documents/document/parse-preview?version_id=v2&offset=100&limit=50",
    );
    expect(fetchMock.mock.calls[1][0]).toContain("/documents/document/parse-preview?chunk_id=chunk+1");
  });

  it("publishes a version with an idempotency key and runs owner trial retrieval", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ publish_status: "published", candidates: [] }), { status: 200 }),
    );

    await publishDocumentVersion("token", "version", "publish", "样例问题全部命中");
    await trialRetrieval("token", "version", "报销上限", 5);

    const publishInit = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/document-versions/version/publish");
    expect(publishInit.method).toBe("POST");
    expect(JSON.parse(String(publishInit.body))).toEqual({ decision: "publish", reason: "样例问题全部命中" });
    expect(publishInit.headers).toMatchObject({ "Idempotency-Key": expect.any(String) });
    expect(fetchMock.mock.calls[1][0]).toContain("/document-versions/version/trial-retrieval");
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({ query: "报销上限", top_k: 5 });
  });

  it("submits corrections against one version and only sends chunking that was set", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ version_id: "v3", job_id: "job", corrected_chunks: 1 }), { status: 200 }),
    );

    await submitDocumentCorrections("token", "document", "v2", [{ chunk_id: "c1", content: "修正" }], "原文第 3 页");
    await reparseDocument("token", "document", "balanced", { chunkMaxTokens: 300 });
    await reparseDocument("token", "document", "auto");

    expect(fetchMock.mock.calls[0][0]).toContain("/documents/document/corrections");
    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({
      version_id: "v2",
      reason: "原文第 3 页",
      items: [{ chunk_id: "c1", content: "修正" }],
    });
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({
      parser_profile: "balanced",
      chunk_max_tokens: 300,
    });
    expect(JSON.parse(String((fetchMock.mock.calls[2][1] as RequestInit).body))).toEqual({ parser_profile: "auto" });
  });

  it("sends cleaning rules with a reparse and previews them for the same document", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ id: "job" }), { status: 200 }),
    );

    await reparseDocument("token", "document", "fast", { removeRepeatedEdges: false, keepHashes: ["a".repeat(64)] });
    await previewCleaning("token", "document", { keepHashes: ["b".repeat(64)], parserProfile: "high_accuracy" });
    await previewCleaning("token", "document", { parserProfile: "auto" });

    expect(JSON.parse(String((fetchMock.mock.calls[0][1] as RequestInit).body))).toEqual({
      parser_profile: "fast",
      remove_repeated_edges: false,
      keep_hashes: ["a".repeat(64)],
    });
    expect(fetchMock.mock.calls[1][0]).toContain("/documents/document/cleaning-preview");
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({
      keep_hashes: ["b".repeat(64)],
      parser_profile: "high_accuracy",
    });
    // Non-native profiles cannot be previewed: the server picks the fallback.
    expect(JSON.parse(String((fetchMock.mock.calls[2][1] as RequestInit).body))).toEqual({});
  });

  it("drives an intake case through its queue endpoints with an idempotent transition", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ id: "case" }), { status: 200 }),
    );

    await listFeedbackCases("token", "workspace", { status: "open", limit: 51, offset: 50 });
    await updateFeedbackCase("token", "case", { category: "retrieval_miss", assignee_id: null });
    await transitionFeedbackCase("token", "case", { status: "resolved", user_visible_reply: "已补充资料" }, "transition-key");
    await runFeedbackCaseRegression("token", "case", "retrieval");
    await createFeedbackCaseEvalQuestion("token", "case", "kb-1");

    expect(fetchMock.mock.calls[0][0]).toContain("/workspaces/workspace/feedback-cases?status=open&limit=51&offset=50");
    const patchInit = fetchMock.mock.calls[1][1] as RequestInit;
    expect(patchInit.method).toBe("PATCH");
    expect(JSON.parse(String(patchInit.body))).toEqual({ category: "retrieval_miss", assignee_id: null });
    const transitionInit = fetchMock.mock.calls[2][1] as RequestInit;
    expect(fetchMock.mock.calls[2][0]).toContain("/feedback-cases/case/transition");
    expect(transitionInit.headers).toMatchObject({ "Idempotency-Key": "transition-key" });
    expect(JSON.parse(String(transitionInit.body))).toEqual({ status: "resolved", user_visible_reply: "已补充资料" });
    expect(JSON.parse(String((fetchMock.mock.calls[3][1] as RequestInit).body))).toEqual({ mode: "retrieval" });
    expect(fetchMock.mock.calls[4][0]).toContain("/feedback-cases/case/eval-question");
    expect(JSON.parse(String((fetchMock.mock.calls[4][1] as RequestInit).body))).toEqual({ knowledge_base_id: "kb-1" });
  });

  it("completes eval anchors, runs a pre-publish eval and reads a case trace", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(
      async () => new Response(JSON.stringify({ id: "x" }), { status: 200 }),
    );
    const anchor = { document_id: "doc-1", quote: "7 天内提交" };

    await updateEvalQuestion("token", "question-1", { evidence_anchors: [anchor], expected_answer: "7 天" });
    await runEval("token", "kb-1", { preview_version_ids: ["version-2"], run_generation: false });
    await getFeedbackCaseTrace("token", "case-1");

    const patchInit = fetchMock.mock.calls[0][1] as RequestInit;
    expect(fetchMock.mock.calls[0][0]).toContain("/eval/questions/question-1");
    expect(patchInit.method).toBe("PATCH");
    expect(JSON.parse(String(patchInit.body))).toEqual({ evidence_anchors: [anchor], expected_answer: "7 天" });
    expect(fetchMock.mock.calls[1][0]).toContain("/knowledge-bases/kb-1/eval/run");
    expect(JSON.parse(String((fetchMock.mock.calls[1][1] as RequestInit).body))).toEqual({
      preview_version_ids: ["version-2"], run_generation: false,
    });
    expect(fetchMock.mock.calls[2][0]).toContain("/feedback-cases/case-1/trace");
  });

  it("cancels an ingestion job through its explicit command endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ id: "job", status: "cancel_requested" }), { status: 200 }),
    );

    await cancelJob("cookie-session", "job");

    expect(fetchMock.mock.calls[0][0]).toContain("/jobs/job/cancel");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
  });

  it("requests generation cancellation through the turn command endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ turn_id: "turn/1", status: "cancel_requested" }), { status: 200 }),
    );

    await expect(cancelChatTurn("cookie-session", "turn/1")).resolves.toEqual({
      turn_id: "turn/1",
      status: "cancel_requested",
    });

    expect(fetchMock.mock.calls[0][0]).toContain("/chat/turns/turn%2F1/cancel");
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(init.method).toBe("POST");
  });

  it("requests assistant cancellation through its explicit turn command endpoint", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(JSON.stringify({ turn_id: "turn/1", status: "cancel_requested" }), { status: 200 }),
    );

    await expect(cancelAssistantTurn("cookie-session", "turn/1")).resolves.toEqual({
      turn_id: "turn/1",
      status: "cancel_requested",
    });

    expect(fetchMock.mock.calls[0][0]).toContain("/assistant/turns/turn%2F1/cancel");
    expect((fetchMock.mock.calls[0][1] as RequestInit).method).toBe("POST");
  });

  it("delivers chat error events and then returns the unchanged done event", async () => {
    const error = vi.fn();
    const done = { type: "done", message_id: "message", conversation_id: "conversation", citations: [] };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(
      `data: ${JSON.stringify({ type: "error", code: "model_budget_exhausted", message: "budget" })}\n\ndata: ${JSON.stringify(done)}\n\n`,
      { status: 200 },
    ));
    await expect(streamChat("token", "kb", { question: "question" }, vi.fn(), undefined, error)).resolves.toEqual(done);
    expect(error).toHaveBeenCalledWith(expect.objectContaining({ code: "model_budget_exhausted" }));
  });

  it("delivers started before later chat stream events", async () => {
    const order: string[] = [];
    const done = { type: "done", message_id: "message", conversation_id: "conversation", citations: [] };
    vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(
      `data: ${JSON.stringify({ type: "started", conversation_id: "conversation", user_message_id: "user-message" })}\n\ndata: ${JSON.stringify({ type: "status", stage: "retrieving" })}\n\ndata: ${JSON.stringify({ type: "delta", delta: "answer" })}\n\ndata: ${JSON.stringify(done)}\n\n`,
      { status: 200 },
    ));

    await streamChat(
      "token",
      "kb",
      { question: "question" },
      () => order.push("delta"),
      () => order.push("status"),
      undefined,
      undefined,
      () => order.push("started"),
    );

    expect(order).toEqual(["started", "status", "delta"]);
  });

  it("treats an interrupted chat stream without a done event as a failure", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(
      'data: {"type":"delta","delta":"partial"}\n\n',
      { status: 200 },
    ));
    const delta = vi.fn();
    await expect(streamChat("token", "kb", { question: "question" }, delta)).rejects.toThrow("流式响应未返回完成事件");
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(delta).toHaveBeenCalledOnce();
  });

  it("resumes an interrupted stream with Last-Event-ID and de-duplicates replayed events", async () => {
    vi.useFakeTimers();
    const first = new Response(
      [
        'id: turn-1:1\ndata: {"type":"started","turn_id":"turn-1","sequence":1,"conversation_id":"conversation","user_message_id":"user"}\n\n',
        'id: turn-1:2\ndata: {"type":"delta","turn_id":"turn-1","sequence":2,"delta":"draft","provisional":true}\n\n',
      ].join(""),
      { status: 200 },
    );
    const done = {
      type: "done",
      turn_id: "turn-1",
      sequence: 5,
      message_id: "message",
      conversation_id: "conversation",
      citations: [],
    };
    const resumed = new Response(
      [
        'id: turn-1:2\ndata: {"type":"delta","turn_id":"turn-1","sequence":2,"delta":"draft","provisional":true}\n\n',
        'id: turn-1:3\ndata: {"type":"correction_start","turn_id":"turn-1","sequence":3,"reason":"unsupported"}\n\n',
        'id: turn-1:4\ndata: {"type":"delta","turn_id":"turn-1","sequence":4,"delta":"confirmed","provisional":false}\n\n',
        `id: turn-1:5\ndata: ${JSON.stringify(done)}\n\n`,
      ].join(""),
      { status: 200 },
    );
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(resumed);
    let content = "";
    const started = vi.fn();
    const correction = vi.fn(() => {
      content = "";
    });

    const pending = streamChat(
      "token",
      "kb",
      { question: "question" },
      (delta) => {
        content += delta;
      },
      undefined,
      undefined,
      undefined,
      started,
      correction,
    );
    await vi.runAllTimersAsync();

    await expect(pending).resolves.toEqual({
      ...done,
      event_id: "turn-1:5",
    });
    expect(content).toBe("confirmed");
    expect(started).toHaveBeenCalledOnce();
    expect(correction).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstHeaders = (fetchMock.mock.calls[0][1] as RequestInit).headers;
    const resumedHeaders = (fetchMock.mock.calls[1][1] as RequestInit).headers;
    expect(firstHeaders).toMatchObject({
      "Idempotency-Key": expect.any(String),
    });
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toMatchObject({
      "Last-Event-ID": "turn-1:2",
      "Idempotency-Key": expect.any(String),
    });
    expect((resumedHeaders as Record<string, string>)["Idempotency-Key"]).toBe(
      (firstHeaders as Record<string, string>)["Idempotency-Key"],
    );
  });

  it("derives replay identity from event_id and bounds reconnect attempts", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockImplementation(async () => new Response("", { status: 200 }));

    const pending = streamChat("token", "kb", { question: "question" }, vi.fn());
    const rejection = expect(pending).rejects.toThrow("流式响应未返回完成事件");
    await vi.runAllTimersAsync();

    await rejection;
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("does not reconnect after an explicit abort", async () => {
    const controller = new AbortController();
    let receivedDelta: (() => void) | undefined;
    const firstDelta = new Promise<void>((resolve) => {
      receivedDelta = resolve;
    });
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(
      'id: turn-1:1\ndata: {"type":"delta","turn_id":"turn-1","sequence":1,"delta":"partial"}\n\n',
      { status: 200 },
    ));

    const pending = streamChat(
      "token",
      "kb",
      { question: "question" },
      () => receivedDelta?.(),
      undefined,
      undefined,
      controller.signal,
    );
    await firstDelta;
    controller.abort();

    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("surfaces stream_resume_unavailable without replaying accepted deltas", async () => {
    vi.useFakeTimers();
    const first = new Response(
      'id: turn-1:1\ndata: {"type":"delta","turn_id":"turn-1","sequence":1,"delta":"partial"}\n\n',
      { status: 200 },
    );
    const unavailable = new Response(
      'id: turn-1:2\ndata: {"type":"error","turn_id":"turn-1","sequence":2,"code":"stream_resume_unavailable","message":"buffer expired"}\n\n',
      { status: 200 },
    );
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(unavailable);
    const delta = vi.fn();
    const streamError = vi.fn();

    const pending = streamChat(
      "token",
      "kb",
      { question: "question" },
      delta,
      undefined,
      streamError,
    );
    const rejection = expect(pending).rejects.toEqual(
      new ChatStreamResumeUnavailableError("buffer expired"),
    );
    await vi.runAllTimersAsync();

    await rejection;
    expect(delta).toHaveBeenCalledOnce();
    expect(streamError).toHaveBeenCalledOnce();
  });

  it("resumes and de-duplicates the assistant main stream", async () => {
    vi.useFakeTimers();
    const first = new Response(
      [
        'id: assistant-turn:1\ndata: {"type":"route_decided","route":"answer","reason":"question","handling":"answer"}\n\n',
        'id: assistant-turn:2\ndata: {"type":"delta","delta":"draft","provisional":true}\n\n',
      ].join(""),
      { status: 200 },
    );
    const done = {
      type: "done",
      message_id: "message",
      conversation_id: "conversation",
      citations: [],
    };
    const resumed = new Response(
      [
        'id: assistant-turn:2\ndata: {"type":"delta","delta":"draft","provisional":true}\n\n',
        'id: assistant-turn:3\ndata: {"type":"correction_start","reason":"unsupported"}\n\n',
        'id: assistant-turn:4\ndata: {"type":"delta","delta":"confirmed","provisional":false}\n\n',
        `id: assistant-turn:5\ndata: ${JSON.stringify(done)}\n\n`,
      ].join(""),
      { status: 200 },
    );
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(resumed);
    let content = "";
    const eventTypes: string[] = [];

    const pending = streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "answer" },
      (event) => {
        eventTypes.push(event.type);
        if (event.type === "correction_start") content = "";
        if (event.type === "delta") content += event.delta;
      },
    );
    await vi.runAllTimersAsync();

    await expect(pending).resolves.toBeUndefined();
    expect(content).toBe("confirmed");
    expect(eventTypes).toEqual([
      "route_decided",
      "delta",
      "correction_start",
      "delta",
      "done",
    ]);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstHeaders = (fetchMock.mock.calls[0][1] as RequestInit).headers;
    const resumedHeaders = (fetchMock.mock.calls[1][1] as RequestInit).headers;
    expect(firstHeaders).toMatchObject({
      "Idempotency-Key": expect.any(String),
    });
    expect((fetchMock.mock.calls[1][1] as RequestInit).headers).toMatchObject({
      "Last-Event-ID": "assistant-turn:2",
      "Idempotency-Key": expect.any(String),
    });
    expect((resumedHeaders as Record<string, string>)["Idempotency-Key"]).toBe(
      (firstHeaders as Record<string, string>)["Idempotency-Key"],
    );
  });

  it("reuses the assistant idempotency key when the first request fails before SSE", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockRejectedValueOnce(new TypeError("network disconnected"))
      .mockResolvedValueOnce(
        new Response(
          'id: assistant-turn:1\ndata: {"type":"clarification_required","message":"clarify","options":[]}\n\n',
          { status: 200 },
        ),
      );

    const pending = streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "auto" },
      vi.fn(),
    );
    await vi.runAllTimersAsync();
    await expect(pending).resolves.toBeUndefined();

    const firstHeaders = (fetchMock.mock.calls[0][1] as RequestInit)
      .headers as Record<string, string>;
    const retryHeaders = (fetchMock.mock.calls[1][1] as RequestInit)
      .headers as Record<string, string>;
    expect(firstHeaders["Idempotency-Key"]).toEqual(expect.any(String));
    expect(retryHeaders["Idempotency-Key"]).toBe(
      firstHeaders["Idempotency-Key"],
    );
    expect(retryHeaders["Last-Event-ID"]).toBeUndefined();
  });

  it("treats an assistant error event as a terminal response", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(
        'id: assistant-turn:1\ndata: {"type":"error","code":"model_budget_exhausted","message":"budget exhausted"}\n\n',
        { status: 200 },
      ),
    );
    const events = vi.fn();

    await expect(streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "answer" },
      events,
    )).resolves.toBeUndefined();

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(events).toHaveBeenCalledOnce();
  });

  it("surfaces assistant stream_resume_unavailable without replaying events", async () => {
    vi.useFakeTimers();
    const first = new Response(
      'id: assistant-turn:1\ndata: {"type":"delta","delta":"partial"}\n\n',
      { status: 200 },
    );
    const unavailable = new Response(
      'id: assistant-turn:2\ndata: {"type":"error","code":"stream_resume_unavailable","message":"assistant buffer expired"}\n\n',
      { status: 200 },
    );
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(unavailable);
    const events = vi.fn();

    const pending = streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "answer" },
      events,
    );
    const rejection = expect(pending).rejects.toEqual(
      new ChatStreamResumeUnavailableError("assistant buffer expired"),
    );
    await vi.runAllTimersAsync();

    await rejection;
    expect(events).toHaveBeenCalledTimes(2);
  });

  it("does not retry an HTTP stream_resume_unavailable response", async () => {
    vi.useFakeTimers();
    const first = new Response(
      'id: assistant-turn:1\ndata: {"type":"delta","delta":"partial"}\n\n',
      { status: 200 },
    );
    const unavailable = new Response(JSON.stringify({
      detail: {
        code: "stream_resume_unavailable",
        message: "resume window expired",
      },
    }), { status: 409 });
    const fetchMock = vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(unavailable);
    const events = vi.fn();

    const pending = streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "answer" },
      events,
    );
    const rejection = expect(pending).rejects.toEqual(
      new ChatStreamResumeUnavailableError("resume window expired"),
    );
    await vi.runAllTimersAsync();

    await rejection;
    expect(events).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("rejects a resumed assistant stream from a different turn before dispatch", async () => {
    vi.useFakeTimers();
    const first = new Response(
      'id: original-turn:1\ndata: {"type":"delta","delta":"partial"}\n\n',
      { status: 200 },
    );
    const wrongTurn = new Response(
      'id: replacement-turn:1\ndata: {"type":"delta","delta":"duplicate"}\n\n',
      { status: 200 },
    );
    vi.spyOn(globalThis, "fetch")
      .mockResolvedValueOnce(first)
      .mockResolvedValueOnce(wrongTurn);
    const events = vi.fn();

    const pending = streamAssistantTurn(
      "token",
      "workspace",
      { input: "question", handling: "answer" },
      events,
    );
    const rejection = expect(pending).rejects.toMatchObject({
      code: "stream_resume_unavailable",
    });
    await vi.runAllTimersAsync();

    await rejection;
    expect(events).toHaveBeenCalledOnce();
  });
});
