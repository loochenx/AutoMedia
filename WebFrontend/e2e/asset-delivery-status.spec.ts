import { expect, test } from "@playwright/test";

const cases = [
  { name: "等待资源不提示人工核对", policy: "asset_delivery_v1", delivery: "pending", label: "等待资源", step: "交付", waiting: true },
  { name: "STRM 核验完成即已交付", policy: "asset_delivery_v1", delivery: "delivered", label: "已交付", step: "交付" },
  { name: "交付回执待核对", policy: "asset_delivery_v1", delivery: "pending", label: "交付待核对", step: "交付" },
  { name: "旧任务保留入库语义", policy: "legacy_emby", delivery: undefined, label: "已入库", step: "历史入库" },
];

for (const sample of cases) {
  test(sample.name, async ({ page }, testInfo) => {
    await page.route("**/api/v1/**", async (route) => {
      const { pathname } = new URL(route.request().url());
      let body: unknown = {};
      if (pathname === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
      else if (pathname === "/api/v1/system/status") body = { components: { database: { ready: true } } };
      else if (pathname === "/api/v1/jobs/track") body = { items: [], missingIds: [] };
      else if (pathname === "/api/v1/jobs/delivery-test") body = {
        id: "delivery-test", kind: "media_pipeline", module: "media", title: "沧元图 S01E100 · 交付状态验收",
        state: sample.waiting ? "waiting_resource" : "succeeded",
        pipelineState: sample.waiting ? "waiting_resource" : "completed", completionPolicy: sample.policy,
        assetDeliveryStatus: sample.delivery, events: [],
      };
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto("/jobs/delivery-test");
    await expect(page.getByRole("heading", { name: "沧元图 S01E100 · 交付状态验收" })).toBeVisible();
    await expect(page.getByText(sample.label, { exact: true })).toHaveCount(1);
    await expect(page.getByText(sample.label, { exact: true })).toBeVisible();
    await expect(page.locator(".stepper li").last()).toHaveText(sample.step);
    if (sample.waiting) {
      await expect(page.getByText("交付待核对", { exact: true })).toHaveCount(0);
      await expect(page.getByRole("heading", { name: "交付状态", exact: true })).toHaveCount(0);
    }
    if (sample.policy === "asset_delivery_v1") {
      await expect(page.getByText("已入库", { exact: true })).toHaveCount(0);
      await expect(page.getByText("播放端", { exact: true })).toHaveCount(0);
      if (sample.delivery !== "delivered") await expect(page.locator(".stepper li").last()).not.toHaveClass("done");
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("delivery-status.png"), fullPage: true });
  });
}
