import { expect, test } from "@playwright/test";

const cases = [
  { name: "已交付仍单独等待识别", policy: "asset_delivery_v1", delivery: "delivered", presentation: "pending", label: "资产已交付", step: "资产交付" },
  { name: "识别成功不能替代交付回执", policy: "asset_delivery_v1", delivery: "pending", presentation: "indexed", label: "交付待核对", step: "交付待核对" },
  { name: "旧任务保留入库语义", policy: "legacy_emby", delivery: undefined, presentation: undefined, label: "已入库", step: "历史入库" },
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
        state: "completed", pipelineState: "completed", completionPolicy: sample.policy,
        assetDeliveryStatus: sample.delivery, presentationStatus: sample.presentation, events: [],
      };
      await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
    });
    await page.goto("/jobs/delivery-test");
    await expect(page.getByRole("heading", { name: "沧元图 S01E100 · 交付状态验收" })).toBeVisible();
    await expect(page.getByText(sample.label, { exact: true }).first()).toBeVisible();
    await expect(page.locator(".stepper li").last()).toHaveText(sample.step);
    if (sample.policy === "asset_delivery_v1") {
      await expect(page.getByText("已入库", { exact: true })).toHaveCount(0);
      await expect(page.getByText(sample.presentation === "indexed" ? "已识别" : "待识别", { exact: true })).toBeVisible();
      if (sample.delivery !== "delivered") await expect(page.locator(".stepper li").last()).not.toHaveClass("done");
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await page.screenshot({ path: testInfo.outputPath("delivery-status.png"), fullPage: true });
  });
}
