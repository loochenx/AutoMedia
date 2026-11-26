import { expect, test } from "@playwright/test";

test("播放器订阅配置在三种尺寸可读、可切换且不显示密码", async ({ page }, testInfo) => {
  let settings = { name: "automedia", username: "luochen", enabled: false, allowRemove: false, tokenLifetimeDays: 30 };
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    if (pathname === "/api/v1/player-subscriptions") {
      if (route.request().method() === "PUT") settings = { ...settings, ...route.request().postDataJSON() };
      body = settings;
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/config?tab=player");
  await expect(page.getByText("automedia", { exact: true })).toBeVisible();
  await expect(page.getByText("luochen", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "复制地址" })).toBeVisible();
  const enable = page.getByRole("switch", { name: "启用播放器订阅" });
  const remove = page.getByRole("switch", { name: "允许播放器取消订阅" });
  await expect(remove).toBeDisabled();
  await enable.click();
  await expect(enable).toBeChecked();
  await expect(remove).toBeEnabled();
  await remove.click();
  await expect(remove).toBeChecked();
  await expect(page.locator('input[type="password"]')).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("player-subscriptions.png"), fullPage: true });
});
