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

const failedJob = {
  ...job,
  id: "job-2",
  module: "resources",
  kind: "subscription_resource_refresh",
  title: "PanSou 订阅资源刷新",
  state: "failed",
  stage: "select",
  canRetry: true,
  canCancel: false,
  error: { code: "pansousearcherror", message: "PanSou 查询仍处于退避期" },
};

// Some failures reach the queue with a code but no prose, and those rows used
// to render nothing at all.
const codeOnlyFailure = {
  ...failedJob,
  id: "job-3",
  title: "全部订阅缺集核对",
  error: { code: "connecttimeout", message: "" },
};

// 选源的作业：任务详情页只给入口，候选列表在订阅页的弹窗里。
const waitingJob = {
  ...job,
  id: "job-4",
  title: "将夜 S01E06 选源",
  state: "waiting_user",
  stage: "awaiting_selection",
  pipelineState: "awaiting_selection",
  canSelectCandidate: true,
  subscriptionId: "sub-1",
  season: 1,
  episode: 6,
  domainTaskId: "task-6",
};

const subscription = {
  id: "sub-1",
  title: "将夜",
  kind: "tv",
  season: 1,
  status: "missing",
  activeTaskCount: 1,
  enabled: true,
  startEpisode: 1,
  episodes: [{ season: 1, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true }],
  resourceRefresh: {},
};

const candidate = {
  id: "cand-1",
  displayName: "将夜（2018）· S01E06",
  title: "名称：将夜",
  transferType: "share",
  source: "测试频道",
  transferUrl: "https://115cdn.com/s/test",
  linkState: "unchecked",
  publishedAt: "2026-08-10T12:00:00Z",
  sources: [{ sourceName: "测试频道", trustScore: 80 }],
};

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem(
      "automedia.activeJobs.v1",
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
        return { items: [job, failedJob, codeOnlyFailure], nextCursor: null };
      }
      if (pathname === "/api/v1/jobs/job-1") {
        return { ...job, events: [], children: [], relatedTasks: [] };
      }
      if (pathname === "/api/v1/jobs/job-2") {
        return { ...failedJob, events: [], children: [], relatedTasks: [] };
      }
      if (pathname === "/api/v1/jobs/job-3") {
        return { ...codeOnlyFailure, events: [], children: [], relatedTasks: [] };
      }
      if (pathname === "/api/v1/jobs/job-4") {
        return { ...waitingJob, events: [], children: [], relatedTasks: [] };
      }
      if (pathname === "/api/v1/subscriptions") return [subscription];
      if (pathname === "/api/v1/subscriptions/sub-1") return subscription;
      if (pathname === "/api/v1/tasks/task-6/candidates") return [candidate];
      return {};
    })();
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
});

test("紧凑页面、任务导航计数和任务详情页在各尺寸下无横向溢出", async ({ page }) => {
  await page.goto("/dashboard");
  await expect(page.getByRole("heading", { name: "系统状态" })).toBeVisible();
  await expect(page.locator(".page-header .muted")).toHaveCount(0);
  await expect(page.getByText("家庭 115")).toBeVisible();
  const recent = page.getByRole("region", { name: "最近入库", exact: true });
  await expect(recent).toHaveCount(0);
  await expect(page.locator(".job-float")).toHaveCount(0);
  await expect(page.locator(".task-follow-count:visible")).toHaveText("1");
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);

  await page.route("**/api/v1/dashboard", (route) => route.fulfill({ json: {
    recentImported: [
      { id: "done", title: "已入库测试剧集", state: "completed", season: 1, episode: 6, completedAt: "2026-08-10T12:00:00Z" },
      { id: "searching", title: "还在搜索测试剧集", state: "pending_search" },
    ],
  } }));
  await page.reload();
  await expect(recent.getByText("已入库测试剧集")).toBeVisible();
  await expect(recent.getByText("第 1 季第 6 集")).toBeVisible();
  await expect(recent.getByText("还在搜索测试剧集")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);

  await page.goto("/jobs/job-1");
  await expect(page.getByRole("heading", { name: "将夜 S01E06 整理任务" })).toBeVisible();
  await expect(page.getByRole("link", { name: "返回任务中心" })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)).toBe(false);
});

test("任务详情的旧抽屉链接重定向到二级页面", async ({ page }) => {
  await page.goto("/jobs?module=media&job=job-1");
  await expect(page).toHaveURL(/\/jobs\/job-1$/);
  await expect(page.getByRole("heading", { name: "将夜 S01E06 整理任务" })).toBeVisible();
});

test("任务详情的选源入口跳到订阅页的候选弹窗", async ({ page }) => {
  await page.goto("/jobs/job-4");
  await expect(page.getByRole("heading", { name: "将夜 S01E06 选源" })).toBeVisible();

  await page.getByRole("button", { name: "选择资源", exact: true }).click();

  await expect(page).toHaveURL(/\/subscriptions\/sub-1\?episode=1x6&task=task-6&action=candidates$/);
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "为 S01E06 选择资源" })).toBeVisible();
  await expect(dialog.getByText("将夜（2018）· S01E06")).toBeVisible();
});

test("失败任务在列表和详情页都显示原因", async ({ page }) => {
  await page.goto("/jobs");
  await expect(page.getByText("PanSou 查询仍处于退避期").first()).toBeVisible();

  await page.goto("/jobs/job-2");
  await expect(page.getByRole("alert")).toContainText("PanSou 查询仍处于退避期");
  const record = page.locator("summary").filter({ hasText: "执行记录与任务信息" });
  await record.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByText(/pansousearcherror/)).toHaveCount(0);
});

test("只有错误码没有描述的失败任务仍然显示原因", async ({ page }) => {
  await page.goto("/jobs");
  await expect(page.locator(".job-failure").filter({ hasText: "connecttimeout" })).toBeVisible();

  await page.goto("/jobs/job-3");
  await expect(page.getByRole("alert")).toContainText("连接超时，任务未完成。");
  await expect(page.getByText(/connecttimeout/)).toHaveCount(0);
});
