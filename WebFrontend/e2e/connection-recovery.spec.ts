import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("服务断连后可以从全局提醒重试，恢复时保留当前页面", async ({ page }, testInfo) => {
  await installMobileFixtures(page);
  let disconnected = true;
  await page.route("**/api/v1/system/connections", route => route.fulfill({
    status: disconnected ? 503 : 200,
    contentType: "application/json",
    body: JSON.stringify(disconnected ? { detail: "服务暂不可用" } : { pan115: [] }),
  }));
  await page.goto("/library");
  const alert = page.getByRole("alert", { name: "服务连接状态" });
  await expect(alert).toBeVisible();
  const retry = alert.getByRole("button", { name: "重试连接", exact: true });
  await expect(retry).toBeEnabled();
  const bounds = await retry.boundingBox();
  expect(bounds).not.toBeNull();
  expect(bounds!.x).toBeGreaterThanOrEqual(0);
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(page.viewportSize()!.width);
  await page.screenshot({ path: testInfo.outputPath("connection-recovery.png") });
  disconnected = false;
  await retry.click();
  await expect(alert).toBeHidden();
  await expect(page).toHaveURL(/\/library$/);
});
