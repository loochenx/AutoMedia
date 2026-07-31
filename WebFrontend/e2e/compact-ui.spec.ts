import { expect, test } from "@playwright/test";

const job = {
  id: "job-1",
  module: "media",
  kind: "media_pipeline",
  title: "将夜 S01E06 整理任务",
  source: "manual",
  state: "running",
  stage: "pending_organize",
  progress: { type: "percent", percent: 50, current: 1, total: 2, unit: "项" },
  createdAt: "2026-07-31T09:00:00+08:00",
  startedAt: "2026-07-31T09:01:00+08:00",
  updatedAt: "2026-07-31T09:02:00+08:00",
  canRetry: false,
  canCancel: true,
};

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      "mediavault.activeJobs.v1",
      JSON.stringify([{ id: "job:job-1", addedAt: Date.now() }]),
    );
  });
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") {
        return { authenticated: true, csrfToken: "test" };
      }
      if (pathname === "/api/v1/dashboard") {
        return {
          stats: { subscriptions: 2, activeTasks: 1 },
          connections: {
            pan115: [{ id: "drive-1", name: "家庭 115", credentialConfigured: true, credentialValid: true, circuitState: "closed", queueDepth: 0 }],
            pansou: { configured: true, resourceRefresh: {} },
          },
        };
      }
      if (pathname === "/api/v1/system/status") {
        return { components: { database: { ready: true } } };
      }
      if (pathname === "/api/v1/jobs/summary") {
        return { modules: { media: { running: 1, waitingUser: 0, failed: 0 } } };
      }
      if (pathname === "/api/v1/jobs/track") {
        return { items: [{ ...job, id: "job:job-1" }], missingIds: [] };
      }
      if (pathname === "/api/v1/jobs") {
        return { items: [job], nextCursor: null };
      }
      if (pathname === "/api/v1/jobs/job-1") {
        return { ...job, events: [], children: [], relatedTasks: [] };
      }
      return {};
    })();
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
});

test("紧凑页面、任务浮窗和抽屉在各尺寸下无横向溢出", async ({ page }) => {
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: "首页" })).toBeVisible();
  await expect(page.locator(".page-header .muted")).toHaveCount(0);
  await expect(page.getByText("资源刷新", { exact: true })).toBeVisible();
  await expect(page.locator(".job-float-head")).toBeVisible();

  await page.goto("/jobs?module=media&job=job-1");
  await expect(page.getByRole("heading", { name: "任务中心" })).toBeVisible();
  await expect(page.locator(".drawer")).toBeVisible();
  await expect(page.getByRole("heading", { name: "将夜 S01E06 整理任务" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);
});
