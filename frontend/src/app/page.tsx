"use client";

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter, useSearchParams } from "next/navigation";
import { deleteConversation, getConversation, renameConversation, submitFeedback } from "@/lib/api/domains/chat";
import { cancelAgentRun } from "@/lib/api/domains/agent-runs";
import { cancelAssistantTurn, streamAssistantTurn } from "@/lib/api/domains/assistant";
import { listKnowledgeBases } from "@/lib/api/domains/knowledge-bases";
import type {
  AgentRun,
  AssistantHandling,
  ClarificationOption,
  AssistantTurnEvent,
  Citation,
  Conversation,
  KnowledgeBase,
  Message,
} from "@/lib/api/types";
import { useAppSession } from "@/components/app-session-provider";
import { useUnsavedChangesOwner } from "@/components/unsaved-changes-provider";
import { Alert } from "@/components/ui/alert";
import { Button, ButtonLink } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EmptyState } from "@/components/ui/empty-state";
import { TextInputDialog } from "@/components/ui/text-input-dialog";
import { IconButton } from "@/components/ui/icon";
import { Skeleton } from "@/components/ui/skeleton";
import { AssistantMessage, type MessageFeedback } from "@/features/workbench/assistant-message";
import { Composer } from "@/features/workbench/composer";
import { WorkbenchInspector } from "@/features/workbench/inspector";
import { PendingApprovalPanel } from "@/features/workbench/pending-approval-panel";
import { agentRunKey, agentRunOptions } from "@/features/workbench/agent-run-query";
import { TaskMessage } from "@/features/workbench/task-message";
import { type Clarification, ClarificationPanel } from "@/features/workbench/clarification-panel";

type LocalMessage = Message & { local?: boolean };
type InspectorTab = "citation" | "agent" | "trace";

type AnswerTarget = {
  conversationId: string;
  userMessageId?: string;
  messageId?: string;
  cancelled?: boolean;
  failure?: string;
};

type AnswerStatus =
  | { kind: "waiting"; label: string; previewFiles?: string[] }
  | { kind: "stopping"; previewFiles?: string[] }
  | { kind: "loading"; target: AnswerTarget; previewFiles?: string[] }
  | { kind: "unavailable"; target: AnswerTarget };

function extractPreviewFiles(event: AssistantTurnEvent): string[] | undefined {
  if ((event.type !== "phase" && event.type !== "status") || event.stage !== "context_packed") {
    return undefined;
  }
  const raw = event.context?.evidence_filenames;
  if (!Array.isArray(raw)) return undefined;
  const cleaned = Array.from(
    new Set(
      raw
        .map((item) => (typeof item === "string" ? item.trim() : ""))
        .filter(Boolean),
    ),
  );
  return cleaned.length ? cleaned : undefined;
}

function formatPreviewFileName(filename: string): string {
  return filename.replace(/\.(md|markdown|txt|pdf|docx?|pptx?|xlsx?)$/i, "") || filename;
}

type ActiveTurn = {
  controller: AbortController;
  id: string;
  runId?: string;
  route?: "answer" | "task" | "clarify" | "cancelled";
  stopRequested: boolean;
  stopOutcome?: "cancelled" | "failed";
  answerDone: boolean;
};

const processingLabel = "正在处理你的问题…";
const stoppedLabel = "本轮生成已停止。";
const answerStages: Record<string, string> = {
  retrieving: "正在查找相关资料…",
  context_packed: "正在根据资料整理回答…",
  drafting: "正在根据资料整理回答…",
  generating: "正在根据资料整理回答…",
  verifying: "正在核对回答和引用来源…",
  regenerating: "正在核对回答和引用来源…",
  no_context: "正在整理可提供的信息…",
  budget_degraded: "已切换到备用模型，正在继续处理…",
  budget_circuit: "正在确认本轮可用额度…",
};

function findSavedAnswer(conversation: Conversation, target: AnswerTarget) {
  const isChatAnswer = (message: Message) => message.role === "assistant" && message.message_kind !== "task";
  if (target.messageId) return conversation.messages.find((message) => (
    message.id === target.messageId && isChatAnswer(message)
  ));
  const userIndex = conversation.messages.findIndex((message) => (
    message.id === target.userMessageId && message.role === "user"
  ));
  if (userIndex < 0) return undefined;
  for (const message of conversation.messages.slice(userIndex + 1)) {
    if (message.role === "user") break;
    if (isChatAnswer(message)) return message;
  }
  return undefined;
}

const enterpriseItStarterPrompts = [
  "VPN 是什么，能做什么？",
  "如何申请新的系统访问权限？",
  "公司设备丢失后应该怎么处理？",
  "帮我创建一个 VPN 故障工单",
];

const gitlabHandbookStarterPrompts = [
  "员工设置系统密码时，最短长度要求是多少个字符？是否强制要求特殊字符？",
  "业务连续性计划（BCP）里，哪位角色负责把 BCP 内容纳入安全事件响应桌面演练？",
  "软件开发生命周期标准中，开发人员在设计阶段需要定义什么安全内容，合并前需经谁批准？",
  "采购金额超过多少需要创建采购订单（PO），每周哪一天执行付款批次？",
];

function resolveStarterPrompts(knowledgeBases: KnowledgeBase[], scopeIds: string[]) {
  const active = scopeIds.length > 0
    ? knowledgeBases.filter((kb) => scopeIds.includes(kb.id))
    : knowledgeBases;
  const targets = active.length > 0 ? active : knowledgeBases;
  const hasGitlabHandbook = targets.some((kb) => /gitlab/i.test(kb.name));
  const hasItSelfService = targets.some((kb) => (
    /(?:^|[^A-Za-z])IT(?:$|[^A-Za-z])/.test(kb.name) || /自助|vpn/i.test(kb.name)
  ));
  if (hasGitlabHandbook && !hasItSelfService) return gitlabHandbookStarterPrompts;
  return enterpriseItStarterPrompts;
}

function makeLocalMessage(
  role: Message["role"],
  content: string,
  messageKind: Message["message_kind"] = "chat",
  agentRunId: string | null = null,
): LocalMessage {
  return {
    id: `local-${Date.now()}-${Math.random().toString(36).slice(2)}`,
    conversation_id: "",
    role,
    message_kind: messageKind,
    agent_run_id: agentRunId,
    content,
    token_in: 0,
    token_out: 0,
    cost: 0,
    latency_ms: 0,
    confidence: null,
    verification_status: null,
    verification_reason: null,
    created_at: new Date().toISOString(),
    citations: [],
    local: true,
  };
}

function stageLabel(stage: string) {
  const labels: Record<string, string> = {
    retrieving: "正在检索资料",
    context_packed: "已整理参考资料",
    drafting: "正在整理回答",
    generating: "正在生成回答",
    regenerating: "正在核对回答",
    verifying: "正在核对来源",
    no_context: "本轮未检索到可用资料",
    budget_degraded: "已切换备用模型",
    budget_circuit: "当前工作区模型预算已暂停",
  };
  return labels[stage] ?? "正在处理";
}

function titleForConversation(conversation: Conversation | null) {
  return conversation?.title.trim() || "新会话";
}

export default function Home() {
  return (
    <Suspense fallback={<main className="min-h-[calc(100dvh-3.5rem)] bg-white p-5 lg:min-h-dvh"><Skeleton className="mx-auto h-[34rem] max-w-[820px] rounded-lg" /></main>}>
      <UnifiedWorkbench />
    </Suspense>
  );
}

function UnifiedWorkbench() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const queryClient = useQueryClient();
  const session = useAppSession();
  const token = session.token;
  const setCurrentWorkspaceId = session.setCurrentWorkspaceId;
  const workspaceId = session.currentWorkspaceId;
  const userId = session.user?.id ?? "";
  const requestedConversationId = searchParams.get("conversation") ?? "";
  const requestedRunId = searchParams.get("run") ?? "";
  const initialKbId = searchParams.get("kb") ?? "";
  const requestedQuestion = searchParams.get("q")?.trim() ?? "";

  const [conversation, setConversation] = useState<Conversation | null>(null);
  const [messages, setMessages] = useState<LocalMessage[]>([]);
  const [input, setInput] = useState("");
  const [scopeIds, setScopeIds] = useState<string[]>([]);
  const [handling, setHandling] = useState<AssistantHandling>("auto");
  const [streaming, setStreaming] = useState(false);
  const [answerStatus, setAnswerStatus] = useState<AnswerStatus | null>(null);
  const [freshAnswerId, setFreshAnswerId] = useState<string | null>(null);
  const [longWait, setLongWait] = useState(false);
  const [turnCanStop, setTurnCanStop] = useState(false);
  const [activeRunId, setActiveRunId] = useState<string | null>(null);
  const [stage, setStage] = useState("");
  const [clarification, setClarification] = useState<Clarification>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [inspectorCitation, setInspectorCitation] = useState<Citation | null>(null);
  const [inspectorCitations, setInspectorCitations] = useState<Citation[]>([]);
  const [inspectorRunId, setInspectorRunId] = useState<string | null>(null);
  const [inspectorTraceMessage, setInspectorTraceMessage] = useState<Message | null>(null);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("citation");
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const isPlatformAdmin = Boolean(session.user?.role === "admin" && !session.user?.is_demo);
  const [renameOpen, setRenameOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [renameBusy, setRenameBusy] = useState(false);
  const [renameError, setRenameError] = useState("");
  const activeTurn = useRef<ActiveTurn | null>(null);
  const answerRead = useRef<AbortController | null>(null);
  const conversationRead = useRef<AbortController | null>(null);
  const viewVersion = useRef(0);
  const timelineRef = useRef<HTMLDivElement>(null);
  const answerScroll = useRef<{ messageId: string; follow: boolean } | null>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const openedConversationRef = useRef("");
  const previousConversationParam = useRef("");
  const openedRunRef = useRef("");
  const appliedQuestionRef = useRef("");
  const previousWorkspaceRef = useRef(workspaceId);
  const expectedConversationWorkspaceRef = useRef("");

  const busy = streaming || answerStatus?.kind === "loading";
  useUnsavedChangesOwner("assistant-operation", busy);

  const knowledgeBasesQuery = useQuery({
    queryKey: ["workbench", "knowledge-bases", userId, workspaceId],
    queryFn: ({ signal }) => listKnowledgeBases(token, { workspaceId, status: "active" }, signal),
    enabled: session.status === "authenticated" && Boolean(token && userId && workspaceId),
    retry: false,
  });
  const knowledgeBases = useMemo(() => knowledgeBasesQuery.data ?? [], [knowledgeBasesQuery.data]);
  const allScopeIds = useMemo(() => knowledgeBases.map((item) => item.id), [knowledgeBases]);
  const scopeLocked = Boolean(conversation && messages.some((message) => !message.local));
  const scopeReady = Boolean(conversation) || (
    !requestedConversationId
    && knowledgeBasesQuery.isSuccess
    && scopeIds.length > 0
    && scopeIds.every((id) => allScopeIds.includes(id))
  );
  const scopeLoading = !conversation && Boolean(workspaceId) && knowledgeBasesQuery.isPending;
  const canManageKnowledgeBases = Boolean(
    session.user?.role === "admin"
      || ["owner", "admin", "platform_admin"].includes(
        session.currentWorkspace?.current_user_role ?? "",
      ),
  );
  const replaceRoute = useCallback((conversationId?: string, runId?: string) => {
    const params = new URLSearchParams();
    if (conversationId) params.set("conversation", conversationId);
    if (runId) params.set("run", runId);
    const query = params.toString();
    router.replace(query ? `/?${query}` : "/", { scroll: false });
  }, [router]);

  const invalidateHistory = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ["sidebar-conversations"] });
    void queryClient.invalidateQueries({ queryKey: ["workbench", "knowledge-bases", userId, workspaceId] });
  }, [queryClient, userId, workspaceId]);

  const applyConversation = useCallback((next: Conversation, options?: { updateRoute?: boolean }) => {
    setConversation(next);
    setMessages(next.messages);
    setScopeIds(next.knowledge_bases.map((item) => item.id));
    setClarification(null);
    if (options?.updateRoute !== false) {
      openedConversationRef.current = next.id;
      replaceRoute(next.id);
    }
    invalidateHistory();
  }, [invalidateHistory, replaceRoute]);

  const loadConversation = useCallback(async (id: string, options?: { updateRoute?: boolean; signal?: AbortSignal }) => {
    if (!token || !id) return;
    const version = viewVersion.current;
    const next = await getConversation(token, id, options?.signal);
    if (options?.signal?.aborted || version !== viewVersion.current) return;
    if (next.workspace_id !== workspaceId) {
      expectedConversationWorkspaceRef.current = next.workspace_id;
      setCurrentWorkspaceId(next.workspace_id);
    }
    setFreshAnswerId(null);
    applyConversation(next, options);
  }, [applyConversation, setCurrentWorkspaceId, token, workspaceId]);

  const loadRun = useCallback(async (id: string, options?: { loadConversation?: boolean; updateRoute?: boolean; signal?: AbortSignal }) => {
    if (!token || !id) return null;
    const version = viewVersion.current;
    const run = await queryClient.fetchQuery(agentRunOptions(token, userId, id));
    if (options?.signal?.aborted || version !== viewVersion.current) return null;
    setActiveRunId(run.id);
    if (options?.loadConversation !== false && run.source_conversation_id) {
      await loadConversation(run.source_conversation_id, options);
    }
    return version === viewVersion.current && !options?.signal?.aborted ? run : null;
  }, [loadConversation, queryClient, token, userId]);

  const resetConversation = useCallback((draft = "") => {
    viewVersion.current += 1;
    activeTurn.current?.controller.abort();
    activeTurn.current = null;
    answerRead.current?.abort();
    answerRead.current = null;
    conversationRead.current?.abort();
    conversationRead.current = null;
    answerScroll.current = null;
    setConversation(null);
    setMessages([]);
    setInput(draft);
    setScopeIds(initialKbId && allScopeIds.includes(initialKbId) ? [initialKbId] : allScopeIds);
    setHandling("auto");
    setStreaming(false);
    setFreshAnswerId(null);
    setAnswerStatus(null);
    setLongWait(false);
    setTurnCanStop(false);
    setActiveRunId(null);
    setClarification(null);
    setError("");
    setNotice("");
    setStage("");
    setInspectorCitation(null);
    setInspectorCitations([]);
    setInspectorRunId(null);
    setInspectorTraceMessage(null);
    setInspectorOpen(false);
    openedConversationRef.current = "";
    openedRunRef.current = "";
  }, [allScopeIds, initialKbId]);

  const readAnswer = useCallback(async (target: AnswerTarget) => {
    if (!token) return;
    answerRead.current?.abort();
    const controller = new AbortController();
    answerRead.current = controller;
    setAnswerStatus((current) => ({
      kind: "loading",
      target,
      previewFiles: current && "previewFiles" in current ? current.previewFiles : undefined,
    }));
    try {
      const next = await getConversation(token, target.conversationId, controller.signal);
      if (controller.signal.aborted) return;
      const answer = findSavedAnswer(next, target);
      if (answer) {
        const timeline = timelineRef.current;
        answerScroll.current = {
          messageId: answer.id,
          follow: !timeline || timeline.scrollHeight - timeline.clientHeight - timeline.scrollTop <= 64,
        };
        setFreshAnswerId(answer.id);
        applyConversation(next, { updateRoute: false });
        setAnswerStatus(null);
        setNotice("");
      } else if (target.cancelled) {
        setNotice(stoppedLabel);
        setAnswerStatus(null);
      } else {
        setAnswerStatus({ kind: "unavailable", target });
      }
    } catch {
      if (!controller.signal.aborted) setAnswerStatus({ kind: "unavailable", target });
    } finally {
      if (answerRead.current === controller) answerRead.current = null;
    }
  }, [applyConversation, token]);

  const taskRunIds = useMemo(
    () => Array.from(new Set([
      ...messages.flatMap((message) => message.agent_run_id ? [message.agent_run_id] : []),
      ...(activeRunId ? [activeRunId] : []),
    ])),
    [activeRunId, messages],
  );
  const runQueries = useQueries({ queries: taskRunIds.map((id) => agentRunOptions(token, userId, id)) });
  const runsById = Object.fromEntries(runQueries.flatMap((query) => query.data ? [[query.data.id, query.data]] : [])) as Record<string, AgentRun>;
  const activeRun = activeRunId ? runsById[activeRunId] : null;

  useEffect(() => {
    if (!knowledgeBases.length) return;
    setScopeIds((current) => {
      if (current.length && current.every((id) => allScopeIds.includes(id))) return current;
      return initialKbId && allScopeIds.includes(initialKbId) ? [initialKbId] : allScopeIds;
    });
  }, [allScopeIds, initialKbId, knowledgeBases.length]);

  useEffect(() => {
    if (!requestedQuestion || requestedQuestion === appliedQuestionRef.current) return;
    appliedQuestionRef.current = requestedQuestion;
    setInput(requestedQuestion);
  }, [requestedQuestion]);

  useEffect(() => {
    const previous = previousConversationParam.current;
    previousConversationParam.current = requestedConversationId;
    if (!requestedConversationId) {
      if (previous && openedConversationRef.current) resetConversation();
      return;
    }
    // During hydration the session token arrives after the URL is already
    // available. Do not mark this Conversation as opened until it can load.
    if (!token) return;
    if (requestedConversationId === openedConversationRef.current) return;
    resetConversation(requestedQuestion);
    openedConversationRef.current = requestedConversationId;
    const controller = new AbortController();
    conversationRead.current = controller;
    void loadConversation(requestedConversationId, { signal: controller.signal, updateRoute: false }).catch((reason) => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "会话加载失败");
    }).finally(() => {
      if (conversationRead.current === controller) conversationRead.current = null;
    });
  }, [loadConversation, requestedConversationId, requestedQuestion, resetConversation, token]);

  useEffect(() => {
    const previousWorkspaceId = previousWorkspaceRef.current;
    if (previousWorkspaceId && previousWorkspaceId !== workspaceId) {
      if (expectedConversationWorkspaceRef.current === workspaceId) {
        // A deep-linked Conversation may belong to another workspace. Its
        // workspace switch is intentional and must retain the open timeline.
        expectedConversationWorkspaceRef.current = "";
      } else {
        // Sidebar workspace changes are explicit navigation. Do not let the
        // previous URL reopen a Conversation from the old workspace.
        resetConversation();
        openedConversationRef.current = requestedConversationId;
        replaceRoute();
      }
    }
    previousWorkspaceRef.current = workspaceId;
  }, [replaceRoute, requestedConversationId, resetConversation, workspaceId]);

  useEffect(() => {
    // Agent deep links follow the same hydration path as Conversations.
    if (!token) return;
    if (!requestedRunId || requestedRunId === openedRunRef.current) return;
    openedRunRef.current = requestedRunId;
    void loadRun(requestedRunId).then((run) => {
      if (!run) return;
      setInspectorRunId(run.id);
      setInspectorTab("agent");
      setInspectorOpen(true);
      if (run.source_conversation_id) replaceRoute(run.source_conversation_id);
    }).catch((reason) => {
      setError(reason instanceof Error ? reason.message : "任务详情加载失败");
    });
  }, [loadRun, replaceRoute, requestedRunId, token]);

  useEffect(() => {
    const onNewConversation = () => {
      resetConversation();
      replaceRoute();
    };
    window.addEventListener("ekc:new-conversation", onNewConversation);
    return () => window.removeEventListener("ekc:new-conversation", onNewConversation);
  }, [replaceRoute, resetConversation]);

  useEffect(() => {
    const savedAnswer = answerScroll.current;
    if (savedAnswer) {
      answerScroll.current = null;
      if (savedAnswer.follow) {
        document.getElementById(`message-${savedAnswer.messageId}`)?.scrollIntoView?.({ block: "start" });
      }
      return;
    }
    const end = endRef.current;
    if (end && typeof end.scrollIntoView === "function") {
      end.scrollIntoView({ block: "end" });
    }
  }, [clarification, messages]);

  const waitingForAnswer = answerStatus?.kind === "waiting";
  useEffect(() => {
    if (!waitingForAnswer) return;
    const timer = window.setTimeout(() => setLongWait(true), 10_000);
    return () => window.clearTimeout(timer);
  }, [waitingForAnswer]);

  useEffect(() => () => {
    viewVersion.current += 1;
    openedRunRef.current = "";
    activeTurn.current?.controller.abort();
    activeTurn.current = null;
    answerRead.current?.abort();
    if (conversationRead.current) {
      conversationRead.current.abort();
      openedConversationRef.current = "";
    }
  }, []);

  const openCitation = useCallback((citation: Citation, allCitations?: Citation[]) => {
    setInspectorCitation(citation);
    setInspectorCitations(allCitations && allCitations.length > 0 ? allCitations : [citation]);
    setInspectorTab("citation");
    setInspectorOpen(true);
  }, []);

  const openRunInspector = useCallback((runId: string) => {
    setInspectorRunId(runId);
    setInspectorTab("agent");
    setInspectorOpen(true);
    void loadRun(runId, { loadConversation: false }).catch(() => undefined);
  }, [loadRun]);

  const openTraceInspector = useCallback((message: Message) => {
    if (!isPlatformAdmin) return;
    setInspectorTraceMessage(message);
    setInspectorTab("trace");
    setInspectorOpen(true);
  }, [isPlatformAdmin]);

  const submitTurn = useCallback(async (
    rawInput?: string,
    overrideHandling?: AssistantHandling,
    reusedLocalMessageId?: string,
    selectedScope?: string[],
    resolvedTicketKey?: string,
  ) => {
    const submittedRaw = rawInput ?? input;
    const turnInput = submittedRaw.trim();
    if (!turnInput || !token || !workspaceId || busy || activeTurn.current) return;
    if (session.budget?.state === "exhausted" || session.budget?.state === "paused") return;
    const turnHandling = overrideHandling ?? handling;
    const turnScopeIds = selectedScope ?? scopeIds;
    if (!conversation && !(selectedScope?.length || scopeReady)) return;
    viewVersion.current += 1;
    const localUser = reusedLocalMessageId
      ? messages.find((message) => message.id === reusedLocalMessageId)
      : null;
    const localMessage = localUser ?? makeLocalMessage("user", turnInput);
    if (!localUser) setMessages((current) => [...current, localMessage]);
    // A clarification still on screen belongs to an earlier, unsent turn.
    const pendingClarification = clarification;
    setClarification(null);
    setError("");
    setNotice("");
    setStage("");
    setFreshAnswerId(null);
    setAnswerStatus({ kind: "waiting", label: processingLabel });
    setLongWait(false);
    setTurnCanStop(false);
    setStreaming(true);
    const controller = new AbortController();
    const turn: ActiveTurn = { controller, id: "", stopRequested: false, answerDone: false };
    activeTurn.current = turn;
    let answerTarget: AnswerTarget | undefined;
    let streamFailure: string | undefined;
    let turnPersisted = false;
    let followupRequired = false;
    let cancelled = false;
    const clearConfirmedDraft = () => {
      setInput((current) => (current === submittedRaw || current.trim() === turnInput ? "" : current));
    };
    try {
      await streamAssistantTurn(
        token,
        workspaceId,
        {
          input: turnInput,
          handling: turnHandling,
          conversation_id: conversation?.id ?? null,
          knowledge_base_ids: conversation ? undefined : turnScopeIds,
          task_knowledge_base_id: turnScopeIds.length === 1 ? turnScopeIds[0] : undefined,
          resolved_ticket_key: resolvedTicketKey,
        },
        (event: AssistantTurnEvent) => {
          if (activeTurn.current !== turn || controller.signal.aborted) return;
          if (event.turn_id && !turn.id) {
            turn.id = event.turn_id;
            setTurnCanStop(true);
          }
          if (event.type === "route_decided") {
            turn.route = event.route;
            // U-01: say which ticket a follow-up was taken to mean.
            if (event.resolved_ticket_key && event.route === "task") setNotice(`已按上文理解为工单 ${event.resolved_ticket_key}。`);
            return;
          }
          if (event.type === "clarification_required") {
            followupRequired = true;
            setAnswerStatus(null);
            clearConfirmedDraft();
            setClarification({
              kind: "route",
              input: turnInput,
              localMessageId: localMessage.id,
              message: event.message,
              options: event.options,
              routeKind: event.kind,
              ticketKey: event.ticket_key,
              needsTicketKey: event.needs === "ticket_key",
            });
            return;
          }
          if (event.type === "clarification_cancelled") {
            // Nothing was persisted: drop the cancel phrase and the earlier
            // unsent question it cancelled.
            cancelled = true;
            setAnswerStatus(null);
            clearConfirmedDraft();
            const dropped = new Set([localMessage.id, pendingClarification?.localMessageId ?? ""]);
            setMessages((current) => current.filter((message) => !(message.local && dropped.has(message.id))));
            setNotice(event.message);
            return;
          }
          if (event.type === "scope_required") {
            followupRequired = true;
            setAnswerStatus(null);
            clearConfirmedDraft();
            setClarification({ kind: "scope", input: turnInput, localMessageId: localMessage.id, message: event.message, options: event.knowledge_bases ?? [] });
            return;
          }
          if (event.type === "permission_denied") {
            setAnswerStatus(null);
            if (event.fallback_handling === "answer") {
              followupRequired = true;
              clearConfirmedDraft();
              setClarification({ kind: "fallback", input: turnInput, localMessageId: localMessage.id, message: event.message, code: event.code });
              return;
            }
            setError(event.message);
            return;
          }
          if (event.type === "user_budget_exhausted" || event.type === "user_budget_overdraft_exhausted") {
            setAnswerStatus(null);
            setError(event.message);
            return;
          }
          if (event.type === "started") {
            turnPersisted = true;
            turn.route = "answer";
            clearConfirmedDraft();
            answerTarget = { conversationId: event.conversation_id, userMessageId: event.user_message_id };
            setMessages((current) => current.map((message) => message.id === localMessage.id
              ? { ...message, id: event.user_message_id, conversation_id: event.conversation_id, local: false }
              : message));
            setConversation((current) => current ?? {
              id: event.conversation_id,
              knowledge_base_id: turnScopeIds.length === 1 ? turnScopeIds[0] : null,
              workspace_id: workspaceId,
              knowledge_bases: [],
              user_id: userId,
              title: turnInput.slice(0, 40),
              created_at: new Date().toISOString(),
              updated_at: new Date().toISOString(),
              messages: [],
            });
            openedConversationRef.current = event.conversation_id;
            replaceRoute(event.conversation_id);
            return;
          }
          if (event.type === "status" || event.type === "phase") {
            if (turn.runId) {
              setStage(event.stage);
            } else {
              const label = answerStages[event.stage];
              const incomingPreviewFiles = extractPreviewFiles(event);
              if (label || incomingPreviewFiles) {
                setAnswerStatus((current) => {
                  if (current?.kind !== "waiting") return current;
                  const nextLabel = label ?? current.label;
                  const nextFiles = incomingPreviewFiles ?? current.previewFiles;
                  if (current.label === nextLabel && current.previewFiles === nextFiles) return current;
                  return { kind: "waiting", label: nextLabel, previewFiles: nextFiles };
                });
              }
            }
            return;
          }
          if (event.type === "run_started") {
            turnPersisted = true;
            setAnswerStatus(null);
            clearConfirmedDraft();
            turn.route = "task";
            turn.runId = event.run_id;
            setTurnCanStop(true);
            setInspectorRunId(event.run_id);
            setInspectorTab("agent");
            setInspectorOpen(true);
            setMessages((current) => current.some((message) => message.agent_run_id === event.run_id)
              ? current
              : [...current, makeLocalMessage("assistant", "任务正在规划。", "task", event.run_id)]);
            void loadRun(event.run_id, { signal: controller.signal }).catch(() => undefined);
            return;
          }
          if (event.type === "approval_required" || event.type === "step_completed" || event.type === "plan") {
            if (turn.runId) void loadRun(turn.runId, { signal: controller.signal }).catch(() => undefined);
            return;
          }
          if (event.type === "error") {
            if (event.code === "generation_cancelled" && turn.route !== "task") {
              turn.stopOutcome = "cancelled";
            } else if (answerTarget && !turn.answerDone) {
              streamFailure = event.message;
            } else if (!turn.answerDone) {
              setError(event.message);
            }
            return;
          }
          if (event.type === "done") {
            if ("conversation_id" in event) {
              if (turn.answerDone) return;
              turnPersisted = true;
              turn.answerDone = true;
              clearConfirmedDraft();
              setTurnCanStop(false);
              if (openedConversationRef.current !== event.conversation_id) {
                openedConversationRef.current = event.conversation_id;
                replaceRoute(event.conversation_id);
              }
              void readAnswer({ conversationId: event.conversation_id, messageId: event.message_id });
            } else if ("run_id" in event) {
              turnPersisted = true;
              clearConfirmedDraft();
              turn.runId = event.run_id;
            }
          }
        },
        controller.signal,
      );
    } catch (reason) {
      if (!controller.signal.aborted && !answerTarget && !turn.answerDone) {
        setError(reason instanceof Error ? reason.message : "助手处理失败，请稍后重试。");
      }
    } finally {
      if (activeTurn.current === turn) {
        if (!turnPersisted && !followupRequired && !cancelled) {
          setMessages((current) => current.filter((message) => message.id !== localMessage.id));
          setInput((current) => current || turnInput);
        }
        activeTurn.current = null;
        setStreaming(false);
        setStage("");
        setTurnCanStop(false);
        if (turnHandling !== "auto") setHandling("auto");
        if (turn.runId) {
          void loadRun(turn.runId).catch(() => undefined);
        } else if (answerTarget && !turn.answerDone && !followupRequired) {
          void readAnswer({
            ...answerTarget,
            cancelled: turn.stopOutcome === "cancelled",
            failure: streamFailure ?? (turn.stopOutcome === "failed" ? "本轮生成失败，请稍后重试。" : undefined),
          });
        } else if (!turn.answerDone) {
          setAnswerStatus(null);
          if (turn.stopOutcome === "cancelled") setNotice(stoppedLabel);
        }
        void queryClient.invalidateQueries({ queryKey: ["session", "budget"] });
      }
    }
  }, [busy, clarification, conversation, handling, input, loadRun, messages, queryClient, readAnswer, replaceRoute, scopeIds, scopeReady, session.budget?.state, token, userId, workspaceId]);

  const stopTurn = useCallback(async () => {
    const turn = activeTurn.current;
    if (!turn || !token || turn.stopRequested || turn.answerDone || (!turn.id && !turn.runId)) return;
    turn.stopRequested = true;
    setTurnCanStop(false);
    setNotice("");
    if (turn.route !== "task") setAnswerStatus({ kind: "stopping" });
    try {
      const result = turn.id ? await cancelAssistantTurn(token, turn.id) : undefined;
      if (activeTurn.current !== turn || turn.answerDone) return;
      const latestRun = turn.runId ? queryClient.getQueryData<AgentRun>(agentRunKey(userId, turn.runId)) : undefined;
      if (turn.route === "task" && turn.runId && latestRun
          && ["planning", "running", "awaiting_approval"].includes(latestRun.status)) {
        const updated = await cancelAgentRun(token, turn.runId);
        if (activeTurn.current !== turn) return;
        await queryClient.cancelQueries({ queryKey: agentRunKey(userId, updated.id) });
        queryClient.setQueryData(agentRunKey(userId, updated.id), updated);
        if (updated.source_conversation_id) {
          await loadConversation(updated.source_conversation_id, { signal: turn.controller.signal });
        }
        if (activeTurn.current !== turn) return;
        if (updated.status === "cancelled") setNotice(stoppedLabel);
      }
      if (result?.status === "cancelled" || result?.status === "failed") {
        turn.stopOutcome = result.status;
        turn.controller.abort();
      }
    } catch {
      if (activeTurn.current !== turn || turn.answerDone) return;
      turn.stopRequested = false;
      setTurnCanStop(true);
      setAnswerStatus((current) => current?.kind === "stopping" ? answerStatus : current);
      setNotice(turn.route === "task" ? "暂时无法确认任务是否已停止。" : "暂时无法确认是否已停止。");
    }
  }, [answerStatus, loadConversation, queryClient, token, userId]);

  const onFeedback = useCallback(async (messageId: string, feedback: MessageFeedback) => {
    if (!token) return;
    const saved = await submitFeedback(token, { ...feedback, message_id: messageId });
    // A report opens (or a rating withdraws) an intake case; show its status
    // next to the message without reloading the conversation.
    setMessages((current) => current.map((message) => (
      message.id === messageId ? { ...message, feedback_case: saved.case ?? null } : message
    )));
    return !!saved.case && !session.user?.is_demo;
  }, [token, session.user?.is_demo]);

  const resolveClarification = useCallback((next: Clarification, option: string) => {
    if (!next) return;
    if (next.kind === "route") {
      void submitTurn(next.input, option as AssistantHandling, next.localMessageId);
      return;
    }
    if (next.kind === "fallback") {
      void submitTurn(next.input, "answer", next.localMessageId);
      return;
    }
    void submitTurn(next.input, "task", next.localMessageId, [option]);
  }, [submitTurn]);

  const chooseRouteOption = useCallback((next: Clarification, option: ClarificationOption) => {
    if (!next || next.kind !== "route") return;
    if (option.input && option.input !== next.input) {
      // The server proposed a read-only rewording ("查看工单 IT-101 的进度");
      // send it as its own turn instead of relabelling the unsent question.
      setMessages((list) => list.filter((message) => !(message.local && message.id === next.localMessageId)));
      void submitTurn(option.input, option.handling, undefined, undefined, next.ticketKey);
      return;
    }
    void submitTurn(next.input, option.handling, next.localMessageId);
  }, [submitTurn]);

  const answerTicketKey = useCallback((next: Clarification, ticketKey: string) => {
    if (!next || next.kind !== "route") return;
    // "Which ticket?" answered: resend the user's own words in auto mode so
    // the action is still judged from them, with the ticket as the object.
    void submitTurn(next.input, "auto", next.localMessageId, undefined, ticketKey);
  }, [submitTurn]);

  const dismissClarification = useCallback(() => {
    const current = clarification;
    if (!current) return;
    setClarification(null);
    // The optimistic user row was never persisted; drop it and hand the
    // question back to the composer instead of leaving a dangling turn.
    setMessages((list) => list.filter((message) => !(message.local && message.id === current.localMessageId)));
    setInput((value) => value || current.input);
  }, [clarification]);

  const renameCurrent = useCallback(async (title: string) => {
    if (!conversation || !token) return;
    setRenameBusy(true);
    setRenameError("");
    try {
      const updated = await renameConversation(token, conversation.id, title);
      applyConversation(updated);
      setRenameOpen(false);
    } catch (reason) {
      setRenameError(reason instanceof Error ? reason.message : "重命名失败");
    } finally {
      setRenameBusy(false);
    }
  }, [applyConversation, conversation, token]);

  const deleteCurrent = useCallback(async () => {
    if (!conversation || !token) return;
    try {
      await deleteConversation(token, conversation.id);
      setDeleteOpen(false);
      resetConversation();
      replaceRoute();
      invalidateHistory();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "删除会话失败");
    }
  }, [conversation, invalidateHistory, replaceRoute, resetConversation, token]);

  const visibleMessages = messages;
  const hasConversationContent = visibleMessages.length > 0 || Boolean(answerStatus) || Boolean(clarification);
  const selectedRunByMessage = (message: Message) => message.agent_run_id
    ? runsById[message.agent_run_id] ?? (message.agent_run_id === activeRun?.id ? activeRun : null)
    : null;
  const fallbackCitationGroup = useMemo(() => {
    for (let idx = visibleMessages.length - 1; idx >= 0; idx -= 1) {
      const msg = visibleMessages[idx];
      if (msg.role === "assistant" && msg.citations?.length) return msg.citations;
    }
    return [];
  }, [visibleMessages]);
  const fallbackCitation = fallbackCitationGroup[0] ?? null;
  const fallbackRunId = useMemo(() => {
    for (let idx = visibleMessages.length - 1; idx >= 0; idx -= 1) {
      const msg = visibleMessages[idx];
      if (msg.agent_run_id) return msg.agent_run_id;
    }
    return null;
  }, [visibleMessages]);
  const canToggleInspector = Boolean(
    inspectorCitation
      || inspectorRunId
      || (isPlatformAdmin && inspectorTraceMessage)
      || fallbackCitation
      || fallbackRunId,
  );

  function toggleInspector() {
    if (inspectorOpen) {
      setInspectorOpen(false);
      return;
    }
    if (!inspectorCitation && !inspectorRunId) {
      if (fallbackCitation) {
        setInspectorCitation(fallbackCitation);
        setInspectorCitations(fallbackCitationGroup);
        setInspectorTab("citation");
      } else if (fallbackRunId) {
        setInspectorRunId(fallbackRunId);
        setInspectorTab("agent");
      }
    }
    setInspectorOpen(true);
  }

  return (
    <main className="flex h-[calc(100dvh-3.5rem)] flex-col bg-white lg:h-dvh">
      <header className="flex min-h-14 items-center justify-between gap-2 border-b border-slate-200 px-3 py-2 sm:px-5">
        <div className="min-w-0">
          <p title={titleForConversation(conversation)} className="truncate text-sm font-semibold leading-5 text-slate-950">{titleForConversation(conversation)}</p>
          {conversation?.knowledge_bases.length ? <p title={conversation.knowledge_bases.map((item) => item.name).join("、")} className="mt-0.5 truncate text-xs leading-4 text-slate-500">{conversation.knowledge_bases.map((item) => item.name).join("、")}</p> : null}
        </div>
        <div className="flex shrink-0 items-center gap-1.5">
          {conversation ? (
            <>
              <IconButton label="重命名会话" icon="edit" disabled={busy} onClick={() => setRenameOpen(true)} />
              <IconButton label="删除会话" icon="trash" disabled={busy} onClick={() => setDeleteOpen(true)} />
            </>
          ) : null}
          {!session.user?.is_demo ? (
            <PendingApprovalPanel token={token} onOpenRun={openRunInspector} />
          ) : null}
          <IconButton
            label={inspectorOpen ? "关闭详情" : "打开详情"}
            icon="panel-right"
            disabled={!canToggleInspector}
            onClick={toggleInspector}
          />
        </div>
      </header>
      <div className="flex min-h-0 flex-1">
        <section className="flex min-w-0 flex-1 flex-col">
          <div ref={timelineRef} role="region" aria-label="会话消息" className="app-scroller min-h-0 flex-1 overflow-y-auto">
            <div className={`mx-auto flex w-full max-w-[820px] flex-col gap-5 px-3 py-5 sm:px-5 ${hasConversationContent ? "" : "min-h-full justify-center"}`}>
              {!hasConversationContent && scopeLoading ? (
                <div className="space-y-3 pb-2" role="status" aria-label="正在加载资料范围">
                  <Skeleton className="h-20 w-full" />
                  <div className="grid grid-cols-2 gap-2 max-[359px]:grid-cols-1">
                    <Skeleton className="h-12 w-full" />
                    <Skeleton className="h-12 w-full" />
                  </div>
                </div>
              ) : null}
              {!hasConversationContent && knowledgeBasesQuery.isError ? (
                <EmptyState
                  title="资料范围暂时不可用"
                  description="无法读取当前工作区的知识库，请检查服务状态后重试。"
                  iconType="alert"
                  className="mb-2 p-6 md:p-8"
                  action={<Button variant="secondary" onClick={() => void knowledgeBasesQuery.refetch()}>重试</Button>}
                />
              ) : null}
              {!hasConversationContent && !workspaceId && !knowledgeBasesQuery.isError ? (
                <EmptyState
                  title="当前没有可用工作区"
                  description="选择一个有权访问的工作区后即可开始使用知识库。"
                  iconType="users"
                  className="mb-2 p-6 md:p-8"
                  action={<ButtonLink href="/workspaces" variant="secondary">切换工作区</ButtonLink>}
                />
              ) : null}
              {!hasConversationContent && workspaceId && knowledgeBasesQuery.isSuccess && knowledgeBases.length === 0 ? (
                <EmptyState
                  title="当前工作区没有可用资料"
                  description={
                    session.user?.is_demo
                      ? "Demo 资料暂时不可用，请稍后重试。"
                      : canManageKnowledgeBases
                        ? "添加或启用知识库后即可开始问答。"
                        : "请切换到其他工作区，或联系工作区管理员配置知识库。"
                  }
                  iconType="database"
                  className="mb-2 p-6 md:p-8"
                  action={
                    session.user?.is_demo
                      ? <Button variant="secondary" onClick={() => void knowledgeBasesQuery.refetch()}>重试</Button>
                      : canManageKnowledgeBases
                        ? <ButtonLink href="/kb">管理知识库</ButtonLink>
                        : <ButtonLink href="/workspaces" variant="secondary">切换工作区</ButtonLink>
                  }
                />
              ) : null}
              {!hasConversationContent && knowledgeBases.length > 0 ? (
                <div className="space-y-4 py-4">
                  <h1 className="text-center text-2xl font-semibold text-slate-950">
                    今天想了解或处理什么？
                  </h1>
                  {!session.user?.is_demo ? (
                    <div className="flex flex-wrap items-center justify-center gap-2 text-xs">
                      <span className="text-slate-500">当前可检索：</span>
                      {knowledgeBases.length > 1 ? (
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => setScopeIds(allScopeIds)}
                          className={`rounded-full border px-3 py-1 font-medium transition-colors ${
                            scopeIds.length === knowledgeBases.length
                              ? "border-brand-300 bg-brand-50 text-brand-700"
                              : "border-slate-200 bg-white text-slate-600 hover:border-slate-300 hover:text-slate-950"
                          }`}
                        >
                          全部资料（{knowledgeBases.length}）
                        </button>
                      ) : null}
                      {knowledgeBases.slice(0, 4).map((kb) => {
                        const selected = scopeIds.length === 1 && scopeIds[0] === kb.id;
                        return (
                          <button
                            key={kb.id}
                            type="button"
                            disabled={busy}
                            onClick={() => setScopeIds([kb.id])}
                            className={`max-w-[14rem] truncate rounded-full border px-3 py-1 font-medium transition-colors ${
                              selected
                                ? "border-brand-300 bg-brand-50 text-brand-700"
                                : "border-slate-200 bg-white text-slate-600 hover:border-slate-300 hover:text-slate-950"
                            }`}
                          >
                            {kb.name}
                          </button>
                        );
                      })}
                    </div>
                  ) : null}
                  <div className="grid grid-cols-1 gap-2.5 min-[480px]:grid-cols-2">
                    {resolveStarterPrompts(knowledgeBases, scopeIds).map((prompt) => (
                      <button
                        key={prompt}
                        type="button"
                        onClick={() => void submitTurn(prompt)}
                        disabled={busy || !scopeReady}
                        className="min-h-12 min-w-0 break-words rounded-lg border border-slate-200 bg-white px-3.5 py-2.5 text-left text-sm leading-5 text-slate-700 transition-colors hover:border-brand-300 hover:bg-slate-50 hover:text-slate-950 disabled:cursor-not-allowed disabled:opacity-45"
                      >
                        {prompt}
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
              {visibleMessages.map((message) => {
                if (message.message_kind === "task" && message.role === "assistant") {
                  return (
                    <TaskMessage
                      key={message.id}
                      message={message}
                      run={selectedRunByMessage(message)}
                      refreshFailed={runQueries[taskRunIds.indexOf(message.agent_run_id ?? "")]?.isError}
                      showAdminMetrics={isPlatformAdmin}
                      onOpen={() => message.agent_run_id && openRunInspector(message.agent_run_id)}
                    />
                  );
                }
                if (message.role === "assistant") {
                  return (
                    <AssistantMessage
                      key={message.id}
                      message={message}
                      justArrived={message.id === freshAnswerId}
                      activeCitation={inspectorOpen && inspectorTab === "citation" ? inspectorCitation : null}
                      showAdminTrace={isPlatformAdmin && !message.local}
                      onCitation={openCitation}
                      onOpenTrace={isPlatformAdmin && !message.local ? openTraceInspector : undefined}
                      onFeedback={!message.local ? onFeedback : undefined}
                    />
                  );
                }
                return <article key={message.id} className="ml-auto max-w-[72%] rounded-lg bg-slate-100 px-3 py-2 text-sm leading-6 text-slate-900"><p className="whitespace-pre-wrap break-words">{message.content}</p></article>;
              })}
              {answerStatus?.kind === "unavailable" ? (
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 py-1 text-sm leading-6 text-slate-700">
                  <p role="status">{answerStatus.target.messageId
                    ? "本轮结果已保存，暂时无法加载。"
                    : answerStatus.target.cancelled
                      ? "本轮生成已停止，暂时无法加载结果。"
                      : answerStatus.target.failure ?? "连接已断开，暂时无法确认本轮结果。"}</p>
                  <button
                    type="button"
                    className="min-h-9 rounded px-1 font-medium text-brand-700 underline underline-offset-4"
                    onClick={() => void readAnswer(answerStatus.target)}
                  >
                    {answerStatus.target.messageId ? "重新加载回答" : "重新检查"}
                  </button>
                </div>
              ) : answerStatus ? (
                <div role="status" className="min-w-0 w-full max-w-[820px] space-y-3 py-1">
                  <div className="flex min-w-0 items-start gap-2.5 text-sm leading-6 text-slate-700">
                    <span aria-hidden="true" className="mt-1.5 size-3.5 shrink-0 rounded-full border-2 border-slate-200 border-t-brand-600 motion-safe:animate-spin" />
                    <div className="min-w-0">
                      <p className="font-medium text-slate-800">{answerStatus.kind === "waiting" ? answerStatus.label : answerStatus.kind === "stopping" ? "正在停止生成…" : "正在加载最终结果…"}</p>
                      {answerStatus.previewFiles?.length ? (
                        <p className="answer-preview-in mt-1 text-xs leading-5 text-slate-500">
                          已定位：
                          {answerStatus.previewFiles.slice(0, 2).map((file, idx) => (
                            <span key={file}>
                              {idx > 0 ? "、" : ""}
                              <span className="text-slate-700">《{formatPreviewFileName(file)}》</span>
                            </span>
                          ))}
                          {answerStatus.previewFiles.length > 2 ? ` 等 ${answerStatus.previewFiles.length} 篇资料` : ""}
                        </p>
                      ) : null}
                      {waitingForAnswer && longWait ? <p className="mt-0.5 text-xs text-slate-500">核对资料可能需要一点时间，完成后会显示完整结果。</p> : null}
                    </div>
                  </div>
                  {answerStatus.kind !== "stopping" ? (
                    <div aria-hidden="true" className="space-y-2 pl-6 pt-0.5">
                      <div className="skeleton h-3 w-11/12 max-w-[640px] rounded" />
                      <div className="skeleton h-3 w-4/5 max-w-[540px] rounded" />
                      <div className="skeleton h-3 w-3/5 max-w-[380px] rounded" />
                    </div>
                  ) : null}
                </div>
              ) : null}
              {stage ? <p role="status" className="text-xs text-slate-500">{stageLabel(stage)}</p> : null}
              {clarification ? (
                <ClarificationPanel
                  clarification={clarification}
                  busy={busy}
                  onRouteOption={(option) => chooseRouteOption(clarification, option)}
                  onTicketKey={(key) => answerTicketKey(clarification, key)}
                  onScope={(id) => resolveClarification(clarification, id)}
                  onFallback={() => resolveClarification(clarification, "answer")}
                  onDismiss={dismissClarification}
                />
              ) : null}
              {error ? <Alert variant="error">{error}</Alert> : null}
              {notice ? <Alert variant="info">{notice}</Alert> : null}
              <div ref={endRef} />
            </div>
          </div>
          <Composer
            value={input}
            onChange={setInput}
            onSubmit={() => void submitTurn()}
            onStop={() => void stopTurn()}
            busy={busy}
            canStop={turnCanStop && answerStatus?.kind !== "loading"}
            budget={session.budget}
            knowledgeBases={knowledgeBases as KnowledgeBase[]}
            scopeIds={scopeIds}
            scopeReady={scopeReady}
            scopeLoading={scopeLoading}
            onScopeIdsChange={setScopeIds}
            scopeLocked={scopeLocked}
            handling={handling}
            onHandlingChange={setHandling}
            alwaysShowHandling={Boolean(session.preferences?.always_show_handling)}
          />
        </section>
        <WorkbenchInspector
          citation={inspectorCitation}
          citations={inspectorCitations}
          onSelectCitation={(next) => setInspectorCitation(next)}
          runId={inspectorRunId}
          traceMessage={isPlatformAdmin ? inspectorTraceMessage : null}
          showAdminTrace={isPlatformAdmin}
          open={inspectorOpen}
          activeTab={inspectorTab}
          onTabChange={setInspectorTab}
          onClose={() => setInspectorOpen(false)}
          token={token}
          onRunUpdated={() => {
            if (inspectorRunId) void loadRun(inspectorRunId).catch(() => undefined);
            void session.refreshSession();
          }}
        />
      </div>
      <TextInputDialog
        open={renameOpen}
        title="重命名会话"
        label="会话名称"
        initialValue={conversation?.title ?? ""}
        maxLength={80}
        submitLabel="保存"
        busy={renameBusy}
        error={renameError}
        onClose={() => { setRenameOpen(false); setRenameError(""); }}
        onSubmit={(title) => void renameCurrent(title)}
      />
      <ConfirmDialog
        open={deleteOpen}
        title="删除会话"
        description={<>将永久删除“{titleForConversation(conversation)}”及其反馈记录，此操作不可恢复。</>}
        confirmLabel="删除会话"
        requiredText={conversation?.title || undefined}
        onClose={() => setDeleteOpen(false)}
        onConfirm={() => void deleteCurrent()}
      />
    </main>
  );
}
