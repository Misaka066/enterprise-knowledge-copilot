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

async function expectNoHorizontalOverflow(page: Page) {
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth <= window.innerWidth,
  )).toBe(true);
}

test("统一输入栏、工具菜单和全局导航在各 viewport 下可用", async ({ page }, testInfo) => {
  await login(page);

  const input = page.getByLabel("助手输入");
  const tools = page.getByRole("button", { name: "知识范围和处理方式" });
  await expect(input).toBeVisible();
  await expect(input).toHaveAttribute("placeholder", "提出问题，或描述需要处理的任务");
  await expect(page.getByRole("tab", { name: "问知识" })).toHaveCount(0);
  await expect(page.getByRole("tab", { name: "办任务" })).toHaveCount(0);

  await tools.click();
  const toolMenu = page.getByRole("menu", { name: "本轮工具" });
  await expect(toolMenu).toBeVisible();
  await expect(toolMenu.getByRole("menuitem", { name: "自动" })).toBeVisible();
  await expect(toolMenu.getByRole("menuitem", { name: "仅查资料" })).toBeVisible();
  await expect(toolMenu.getByRole("menuitem", { name: "执行任务" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(toolMenu).toBeHidden();
  await expect(tools).toBeFocused();

  const viewport = testInfo.project.use.viewport;
  if ((viewport?.width ?? 0) < 1024) {
    const trigger = page.getByRole("button", { name: "打开菜单" });
    await trigger.click();
    const drawer = page.getByRole("dialog", { name: "Enterprise Knowledge" });
    await expect(drawer).toBeVisible();
    await expect(drawer.getByRole("navigation", { name: "主导航" })).toBeVisible();
    await expect(drawer.getByRole("region", { name: "会话历史" })).toBeVisible();
    await expect.poll(() => drawer.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      const overlay = element.parentElement?.getBoundingClientRect();
      return {
        left: Math.round(rect.left),
        top: Math.round(rect.top),
        matchesOverlay: Boolean(
          overlay
          && Math.abs(rect.width - overlay.width) <= 1
          && Math.abs(rect.height - overlay.height) <= 1,
        ),
        fillsViewport:
          rect.width >= window.innerWidth - 20
          && rect.width <= window.innerWidth
          && rect.height >= window.innerHeight - 20
          && rect.height <= window.innerHeight,
        rect: { width: rect.width, height: rect.height },
        inner: { width: window.innerWidth, height: window.innerHeight },
      };
    })).toMatchObject({
      left: 0,
      top: 0,
      matchesOverlay: true,
      fillsViewport: true,
    });
    await page.keyboard.press("Escape");
    await expect(drawer).toBeHidden();
    await expect(trigger).toBeFocused();
  } else {
    const trigger = page.getByRole("button", { name: "打开账号菜单" });
    await trigger.click();
    const menu = page.getByRole("menu", { name: "账号菜单" });
    await expect(menu).toBeVisible();
    await expect.poll(() => menu.evaluate((element) => {
      const rect = element.getBoundingClientRect();
      return rect.left >= 8
        && rect.top >= 8
        && rect.right <= window.innerWidth - 8
        && rect.bottom <= window.innerHeight - 8;
    })).toBe(true);
    await page.keyboard.press("Escape");
    await expect(menu).toBeHidden();
    await expect(trigger).toBeFocused();
  }

  await expect(page.locator('nav[aria-label="移动端主导航"]')).toHaveCount(0);
  await expectNoHorizontalOverflow(page);
});
