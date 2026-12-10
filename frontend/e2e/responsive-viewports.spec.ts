import { expect, test, type Page } from "@playwright/test";

const ADMIN_EMAIL = "admin@example.com";
const ADMIN_PASSWORD = "admin-demo-2026";
const DEMO_EMAIL = "demo@example.com";
const DEMO_PASSWORD = "Vault-Board-7qN3sR4kW2";

// UX 审计 2026-08-15「保留边界」要求补验的四个目标视口。
const AUDIT_VIEWPORTS = [
  { width: 1440, height: 900 },
  { width: 1024, height: 768 },
  { width: 390, height: 844 },
  { width: 320, height: 844 },
];

async function login(page: Page, email = ADMIN_EMAIL, password = ADMIN_PASSWORD) {
  await page.goto("/login");
  await page.getByLabel("电子邮箱").fill(email);
  await page.getByRole("textbox", { name: "密码", exact: true }).fill(password);
  await page.getByRole("button", { name: "登录" }).click();
  await expect(page).toHaveURL(/\/$/);
}

async function expectNoHorizontalOverflow(page: Page) {
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth,
  )).toBe(true);
}

function mainStarterPrompt(page: Page, name: string) {
  // 侧栏「新会话」建议与主区 starter prompt 同名，限定主区避免 strict mode 冲突。
  return page.getByRole("main").getByRole("button", { name });
}

test("审计四视口下登录页、工作台与知识库列表无横向溢出且核心控件可达", async ({ page }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop-chromium", "显式视口循环只需运行一次");

  const consoleErrors: string[] = [];
  page.on("pageerror", (error) => consoleErrors.push(error.message));

  for (const viewport of AUDIT_VIEWPORTS) {
    await page.setViewportSize(viewport);

    await page.goto("/login");
    await expect(page.getByLabel("电子邮箱")).toBeVisible();
    await expect(page.getByRole("textbox", { name: "密码", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "登录" })).toBeVisible();
    await expectNoHorizontalOverflow(page);
  }

  await login(page);

  for (const viewport of AUDIT_VIEWPORTS) {
    await page.setViewportSize(viewport);

    await page.goto("/");
    await expect(page.getByLabel("助手输入")).toBeVisible();
    await expect(page.getByRole("heading", { name: "今天想了解或处理什么？" })).toBeVisible();
    await expect(page.getByText("当前可检索：")).toBeVisible();
    await expect(page.getByRole("button", { name: "发送" })).toBeVisible();
    await expectNoHorizontalOverflow(page);

    await page.goto("/kb");
    await expect(page.locator("article").first()).toBeVisible();
    await expectNoHorizontalOverflow(page);
  }

  expect(consoleErrors).toEqual([]);
});

test("最窄审计视口下 Demo 模拟任务审批闭环可完成", async ({ page, browser }, testInfo) => {
  test.skip(testInfo.project.name !== "desktop-chromium", "显式视口循环只需运行一次");

  const consoleErrors: string[] = [];
  page.on("pageerror", (error) => consoleErrors.push(error.message));

  // Demo 账号在最窄视口发起模拟工单任务。
  await page.setViewportSize({ width: 320, height: 844 });
  await login(page, DEMO_EMAIL, DEMO_PASSWORD);
  await mainStarterPrompt(page, "帮我创建一个 VPN 故障工单").click();
  await expect(page.getByText("等待审批").first()).toBeVisible({ timeout: 30_000 });
  await expectNoHorizontalOverflow(page);

  // admin 在同一视口从待审批队列批准；真复核下 admin 不能自批，
  // Demo 模拟任务渲染为队列内联的「Demo 模拟写操作」区块。
  const adminContext = await browser.newContext({ viewport: { width: 320, height: 844 } });
  const adminPage = await adminContext.newPage();
  adminPage.on("pageerror", (error) => consoleErrors.push(error.message));
  try {
    await login(adminPage);
    await adminPage.getByRole("button", { name: "待审批任务" }).click();
    const queue = adminPage.getByRole("dialog", { name: "待审批任务" });
    await expect(queue).toBeVisible();
    const demoSection = queue.locator("section", { hasText: "Demo 模拟写操作" }).first();
    await expect(demoSection).toBeVisible({ timeout: 15_000 });
    await expectNoHorizontalOverflow(adminPage);

    await demoSection.getByRole("button", { name: "批准" }).click();
    await expect(queue.getByText("模拟任务已批准。")).toBeVisible({ timeout: 30_000 });
    await expectNoHorizontalOverflow(adminPage);
  } finally {
    await adminContext.close();
  }

  expect(consoleErrors).toEqual([]);
});
