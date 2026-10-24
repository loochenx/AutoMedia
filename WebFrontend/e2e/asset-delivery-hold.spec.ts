import { expect, test } from "@playwright/test";

test("交付暂停保留原阶段，恢复被拒时继续暂停", async ({ page }, testInfo) => {
  let resumeRequests = 0;
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    let body: unknown = {};
    if (pathname.endsWith("/retry")) {
      resumeRequests += 1;
      await route.fulfill({ status: 409, contentType: "application/json", body: JSON.stringify({ detail: "目录绑定已变化，请先恢复原配置" }) });
      return;
    }
    if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
    else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
    else if (pathname === "/api/v1/jobs/held-delivery") body = {
      id: "held-delivery", kind: "media_pipeline", module: "media", title: "沧元图 S01E100 · 暂停恢复验收",
      state: "waiting_user", pipelineState: "transferring", completionPolicy: "asset_delivery_v1",
      assetDeliveryStatus: "not_started", deliveryHeld: true, deliveryHoldCode: "delivery_binding_changed",
      deliveryHoldReason: "媒体目录绑定已变化，请核对原挂载", canRetry: true, canCancel: false,
      canSelectCandidate: false, events: [],
    };
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/jobs/held-delivery");
  await expect(page.getByText("交付已暂停", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("媒体目录绑定已变化，请核对原挂载", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "安全取消" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "选源", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "恢复交付" }).click();
  await expect(page.getByText("目录绑定已变化，请先恢复原配置", { exact: true })).toBeVisible();
  expect(resumeRequests).toBe(1);
  await expect(page.getByText("交付已暂停", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("资产已交付", { exact: true })).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("delivery-held.png"), fullPage: true });
});
