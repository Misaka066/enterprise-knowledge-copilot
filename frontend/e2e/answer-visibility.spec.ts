import { expect, test } from "@playwright/test";

const conversationId = "wait-smoke";
const userMessageId = "turn-user";
const answerMessageId = "turn-answer";
const question = "报销需要哪些材料？";
const citation = {
  document_id: "policy-1",
  filename: "报销制度.pdf",
  version_no: 1,
  page: 3,
  snippet: "报销时需附发票。",
  knowledge_base_id: "kb-1",
  knowledge_base_name: "财务制度",
};

function message(id: string, role: "user" | "assistant", content: string) {
  return { id, role, content, message_kind: "chat", citations: [] };
}

test("等待期间只显示状态，读取后展示答案和来源，并保持历史阅读位置", async ({ page }) => {
  const history = Array.from({ length: 24 }, (_, index) => message(
    `history-${index}`,
    index % 2 === 0 ? "user" : "assistant",
    `会话中的历史消息 ${index}`,
  ));
  const conversation = {
    id: conversationId,
    workspace_id: "workspace-1",
    knowledge_bases: [{ id: "kb-1", name: "财务制度" }],
    title: "报销咨询",
  };
  let conversationReads = 0;
  let doneSent = false;
  let releaseResult!: () => void;
  const resultReady = new Promise<void>((resolve) => { releaseResult = resolve; });
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const headers = {
      "access-control-allow-origin": new URL(page.url()).origin,
      "access-control-allow-credentials": "true",
      "access-control-allow-headers": "content-type, x-request-id",
      "access-control-allow-methods": "GET, OPTIONS",
    };
    if (request.method() === "OPTIONS") return route.fulfill({ status: 204, headers });
    const path = new URL(request.url()).pathname.split("/api/v1")[1];
    if (path === `/conversations/${conversationId}`) {
      conversationReads += 1;
      if (!doneSent) {
        return route.fulfill({ headers, json: { ...conversation, messages: history } });
      }
      await resultReady;
      return route.fulfill({ headers, json: {
        ...conversation,
        messages: [...history, message(userMessageId, "user", question), {
          ...message(answerMessageId, "assistant", "需要准备发票 [1]。"),
          verification_status: "supported",
          citations: [citation],
        }],
      } });
    }
    const responses: Record<string, unknown> = {
      "/auth/me": { id: "user-1", role: "user", display_name: "测试用户" },
      "/auth/me/budget": { state: "available" },
      "/users/me/preferences": { always_show_handling: false },
      "/workspaces": [{ id: "workspace-1", name: "研发", current_user_role: "member" }],
      "/knowledge-bases": [{ id: "kb-1", name: "财务制度", status: "active" }],
    };
    return route.fulfill({ headers, json: responses[path] ?? [] });
  });
  await page.addInitScript(() => {
    const originalFetch = window.fetch.bind(window);
    window.fetch = (input, init) => {
      if (typeof input !== "string" || !input.endsWith("/assistant/turns")) return originalFetch(input, init);
      const encoder = new TextEncoder();
      return Promise.resolve(new Response(new ReadableStream({
        start(controller) {
          const push = (event: Event) => {
            const frame = (event as CustomEvent).detail;
            if (frame) controller.enqueue(encoder.encode(`data: ${JSON.stringify(frame)}\n\n`));
            else {
              controller.close();
              window.removeEventListener("test:answer-frame", push);
            }
          };
          window.addEventListener("test:answer-frame", push);
        },
      }), { headers: { "Content-Type": "text/event-stream" } }));
    };
  });
  const send = (frame: object | null) => page.evaluate((detail) => {
    window.dispatchEvent(new CustomEvent("test:answer-frame", { detail }));
  }, frame);

  try {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(`/?conversation=${conversationId}`);
    const historyEnd = page.getByText("会话中的历史消息 23", { exact: true });
    await expect(historyEnd).toBeVisible();
    const historyReads = conversationReads;
    const input = page.getByLabel("助手输入");
    await input.fill(question);
    await input.press("Enter");
    await expect(page.getByText("正在处理你的问题…")).toBeVisible();
    await send({ type: "started", turn_id: "turn-1", conversation_id: conversationId, user_message_id: userMessageId });
    await send({ type: "phase", stage: "retrieving" });
    await expect(page.getByText("正在查找相关资料…")).toBeVisible();
    await expect(page.getByRole("button", { name: "停止", exact: true })).toBeEnabled();
    await send({ type: "delta", delta: "可撤回的草稿", provisional: true });
    await send({ type: "phase", stage: "verifying" });
    await send({ type: "correction_start", reason: "unsupported" });
    await send({ type: "delta", delta: "尚未保存的修正稿", provisional: false });
    await expect(page.getByText("正在核对回答和引用来源…")).toBeVisible();
    await expect(page.getByText("核对资料可能需要一点时间，完成后会显示完整结果。")).toBeInViewport({ timeout: 15_000 });
    await expect(page.getByText(/可撤回的草稿|尚未保存的修正稿/)).toHaveCount(0);

    expect(conversationReads).toBe(historyReads);
    doneSent = true;
    await send({ type: "done", conversation_id: conversationId, message_id: answerMessageId });
    await send(null);
    await expect(page.getByText("正在加载最终结果…")).toBeVisible();
    await expect(page.getByRole("button", { name: "停止", exact: true })).toBeDisabled();
    const timeline = page.getByRole("region", { name: "会话消息" });
    await timeline.evaluate((element) => { element.scrollTop = 0; });
    releaseResult();
    await expect(page.getByText(/需要准备发票/)).toHaveCount(1);
    await expect.poll(() => timeline.evaluate((element) => element.scrollTop)).toBe(0);
    await expect(page.getByText("正在加载最终结果…")).toHaveCount(0);
    expect(conversationReads).toBe(historyReads + 1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    await page.getByRole("button", { name: "查看引用 1" }).click();
    const inspector = page.getByRole("complementary", { name: "详情", exact: true })
      .or(page.getByRole("dialog", { name: "来源详情" }));
    await expect(inspector.getByText("报销时需附发票。")).toBeVisible();
  } finally {
    releaseResult();
  }
});
