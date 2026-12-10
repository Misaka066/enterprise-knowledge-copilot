import { expect, test, type Page } from "@playwright/test";

const ADMIN_EMAIL = "admin@example.com";
const ADMIN_PASSWORD = "admin-demo-2026";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("电子邮箱").fill(ADMIN_EMAIL);
  await page.getByRole("textbox", { name: "密码", exact: true }).fill(ADMIN_PASSWORD);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/$/);
}

async function firstKnowledgeBaseId(page: Page) {
  await page.goto("/kb");
  const firstRow = page.locator("article").first();
  await expect(firstRow).toBeVisible();
  await firstRow.getByRole("button", { name: /更多操作$/ }).click();
  const openWorkbench = page.getByRole("menuitem", { name: "在工作台提问" });
  await expect(openWorkbench).toBeVisible();
  const href = await openWorkbench.getAttribute("href");
  const id = href ? new URL(href, page.url()).searchParams.get("kb") : null;
  expect(id).toBeTruthy();
  await page.keyboard.press("Escape");
  return id!;
}

async function expectNoHorizontalOverflow(page: Page) {
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth,
  )).toBe(true);
}

test("管理员可通过统一工作台和兼容入口完成核心路径", async ({ page }) => {
  const consoleErrors: string[] = [];
  page.on("pageerror", (error) => consoleErrors.push(error.message));

  await login(page);
  await expect(page.getByLabel("助手输入")).toBeVisible();
  await expect(page.getByRole("tab", { name: "问知识" })).toHaveCount(0);
  await expect(page.getByRole("tab", { name: "办任务" })).toHaveCount(0);

  await page.goto("/admin/settings");
  await expect(page.getByRole("heading", { name: "系统设置" })).toBeVisible();
  await expect(page.getByRole("button", { name: "AI 策略", exact: true })).toBeVisible();

  const knowledgeBaseId = await firstKnowledgeBaseId(page);

  await page.goto(`/kb/${knowledgeBaseId}/chat?q=${encodeURIComponent("仅预填问题")}`);
  await expect(page.getByLabel("助手输入")).toHaveValue("仅预填问题");
  expect(new URL(page.url()).searchParams.has("mode")).toBe(false);

  await page.goto(`/agent?kb=${knowledgeBaseId}&q=${encodeURIComponent("仅预填任务")}`);
  await expect(page.getByLabel("助手输入")).toHaveValue("仅预填任务");
  expect(new URL(page.url()).searchParams.has("mode")).toBe(false);

  await page.goto("/");
  const input = page.getByLabel("助手输入");
  await input.fill("VPN 高优先级响应时间是多少？");
  await expect(page.getByRole("button", { name: "发送" })).toBeEnabled();
  const assistantRequest = page.waitForRequest((request) => (
    request.method() === "POST"
    && /\/api\/v1\/workspaces\/[^/]+\/assistant\/turns$/.test(new URL(request.url()).pathname)
  ));
  await input.press("Enter");
  const request = await assistantRequest;
  const payload = request.postDataJSON() as { handling?: string; knowledge_base_ids?: string[] };
  expect(payload.handling).toBe("auto");
  expect(payload.knowledge_base_ids?.length).toBeGreaterThan(0);
  await expect(input).toHaveValue("");

  await expectNoHorizontalOverflow(page);
  expect(consoleErrors).toEqual([]);
});
