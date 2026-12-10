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

test("登录边界和运营页面保持新的权限与信息架构", async ({ page }) => {
  await page.goto("/admin/users");
  await expect(page).toHaveURL(/\/login\?next=/);

  await login(page);

  await page.goto("/settings");
  await expect(page.getByRole("heading", { name: "个人设置" })).toBeVisible();
  await expect(page.getByLabel("始终显示处理方式选择器")).toBeVisible();
  await expect(page.getByLabel("自定义最大输出")).toHaveCount(0);

  await page.goto("/admin/settings");
  await expect(page.getByRole("heading", { name: "系统设置" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "系统设置分类" })).toBeVisible();
  await expect(page.getByRole("button", { name: "模型与连接", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "检索策略", exact: true })).toBeVisible();

  await page.goto("/admin/users");
  await expect(page.getByRole("heading", { name: "用户管理" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "用户" })).toBeVisible();

  await page.goto("/workspaces");
  await expect(page.getByRole("heading", { name: "工作区", exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "工作区列表" })).toBeVisible();

  await page.goto("/memories");
  await expect(page.getByRole("heading", { name: "个人记忆" })).toBeVisible();

  const knowledgeBaseId = await firstKnowledgeBaseId(page);
  await page.goto(`/kb/${knowledgeBaseId}/jobs`);
  await expect(page.getByRole("heading", { name: "处理记录", exact: true })).toBeVisible();
  await expect(page.getByText("自动刷新", { exact: true })).toBeVisible();

  await page.goto(`/kb/${knowledgeBaseId}/graph`);
  await expect(page.getByRole("heading", { name: "知识图谱" })).toBeVisible();
  await expect(page.getByText(/GraphRAG|实体/).first()).toBeVisible();

  await expectNoHorizontalOverflow(page);
});
