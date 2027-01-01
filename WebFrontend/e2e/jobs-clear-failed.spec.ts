import { expect, test } from "@playwright/test";

test("仅媒体任务失败时可以清除，列表计数与通知同步刷新", async ({ page }) => {
  let cleared = false;
  let writes = 0;
  const job = {
    id: "media:failed-episode", module: "media", function: "transfer", kind: "media_pipeline",
    title: "测试剧 S01E03", source: "subscription", state: "failed", stage: "transfer",
    createdAt: "2026-10-28T10:00:00Z", updatedAt: "2026-10-28T10:00:00Z",
    canRetry: true, canCancel: true, error: { code: "test", message: "转存失败" },
    progress: { type: "indeterminate", current: 0, total: 1 },
  };
  await page.route("**/api/v1/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    let body: unknown = {};
    if (path === "/api/v1/auth/session") body = { authenticated: true, csrfToken: "test" };
    if (path === "/api/v1/jobs/summary") {
      const failed = cleared ? 0 : 1;
      body = { modules: { media: { failed } }, functions: { transfer: { failed } },
        clearableFailedCount: failed, clearableCount: 0, attentionCount: failed, queue: {} };
    }
    if (path === "/api/v1/jobs") body = { items: cleared ? [] : [job], nextCursor: null };
    if (path === "/api/v1/notifications") body = { unread: cleared ? 0 : 1, items: cleared ? [] : [job] };
    if (path === "/api/v1/jobs/clear-failed") {
      expect(route.request().method()).toBe("POST");
      writes += 1;
      cleared = true;
      body = { deletedJobs: 0, hiddenJobs: 1, hiddenMediaTasks: 0 };
    }
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
  await page.goto("/jobs?state=done");
  await expect(page.getByText("测试剧 S01E03", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "更多操作" }).click();
  await page.getByRole("menuitem", { name: "清除失败记录" }).click();
  await expect(page.getByRole("dialog")).toContainText("作业详情、转存记录和原有重试入口保留");
  expect(writes).toBe(0);
  await page.getByRole("button", { name: "确认清除" }).click();
  await expect(page.getByText("已从列表隐藏 1 条失败记录")).toBeVisible();
  await expect(page.locator(".empty")).toContainText("暂无任务");
  await expect(page.getByText("测试剧 S01E03", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "待我处理 0", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "通知", exact: true })).toBeVisible();
  expect(writes).toBe(1);
  await page.getByRole("button", { name: "更多操作" }).click();
  await expect(page.getByRole("menuitem", { name: "清除失败记录" })).toBeDisabled();
});
