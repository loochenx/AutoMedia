import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

function job(title: string, id = "job:poll-detail", state = "running") {
  return { id, kind: "list_refresh", module: "system", function: "system", stage: "system",
    title, state, canCancel: state === "running", events: [], children: [], relatedTasks: [],
    progress: { current: 0, total: 0, type: "indeterminate" } };
}

test("加载更多后，运行中列表自动更新且保留第二页", async ({ page }) => {
  await installMobileFixtures(page);
  let updated = false;
  let reads = 0;
  await page.route("**/api/v1/jobs?*", route => {
    reads += 1;
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    return route.fulfill({ json: cursor ? { items: [job("第二页任务", "job:poll-second")], nextCursor: null }
      : { items: [job(updated ? "已更新的运行进度" : "最初的运行进度")], nextCursor: "page-two" } });
  });
  await page.goto("/jobs?state=running");
  await expect(page.getByText("最初的运行进度")).toBeVisible();
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(page.getByText("第二页任务")).toBeVisible();
  const initialReads = reads;
  updated = true;
  await expect(page.getByText("已更新的运行进度")).toBeVisible({ timeout: 10000 });
  await expect(page.getByText("第二页任务")).toBeVisible();
  await expect(page.getByText("最初的运行进度")).toHaveCount(0);
  expect(reads).toBeGreaterThan(initialReads);
  expect(new URL(page.url()).searchParams.get("state")).toBe("running");
});

test("待办加载更多后，另一处解决的项目自动消失，第二页仍保留", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/jobs/summary", route => route.fulfill({ json: { decisionInbox: true, functions: {} } }));
  let resolved = false;
  const item = (id: string, title: string) => ({ id, title, kind: "job", ownerId: id, cursor: id });
  await page.route("**/api/v1/reviews/inbox?*", route => {
    const cursor = new URL(route.request().url()).searchParams.get("cursor");
    return route.fulfill({ json: cursor ? { total: resolved ? 2 : 3, items: [item("job:second", "第二页待办")], nextCursor: null }
      : { total: resolved ? 2 : 3, items: [...(resolved ? [] : [item("job:resolved", "另一页处理的待办")]), item("job:kept", "仍需处理")],
          nextCursor: "more" } });
  });
  await page.clock.install();
  await page.goto("/jobs?state=attention");
  await expect(page.getByText("另一页处理的待办")).toBeVisible();
  await page.getByRole("button", { name: "加载更多" }).click();
  await expect(page.getByText("第二页待办")).toBeVisible();
  resolved = true;
  await page.clock.runFor(20_100);
  await expect(page.getByText("另一页处理的待办")).toHaveCount(0);
  await expect(page.getByText("第二页待办")).toBeVisible();
  await expect(page.getByText(/已显示 2 项 · 共 2 项/)).toHaveCount(0);
});

test("任务详情读取暂时失败保留快照，恢复后只读刷新且不重复写", async ({ page }) => {
  await installMobileFixtures(page);
  let outcome = "initial";
  let writes = 0;
  await page.route("**/api/v1/jobs/**", route => {
    if (!decodeURIComponent(new URL(route.request().url()).pathname).endsWith("/job:poll-detail")) return route.fallback();
    if (route.request().method() !== "GET") writes++;
    if (outcome === "offline") return route.fulfill({ status: 503, json: { detail: "暂时离线" } });
    return route.fulfill({ json: outcome === "initial" ? job("正在运行的详情") : job("恢复连接并已完成", undefined, "succeeded") });
  });
  await page.clock.install();
  await page.goto("/jobs/job%3Apoll-detail");
  await expect(page.getByRole("heading", { name: "正在运行的详情" })).toBeVisible();
  outcome = "offline";
  await page.clock.runFor(4800);
  await expect(page.getByText(/暂时无法刷新，显示上次读取的结果/)).toBeVisible();
  await expect(page.getByRole("heading", { name: "正在运行的详情" })).toBeVisible();
  await expect(page.getByRole("button", { name: "重新读取" })).toBeEnabled();
  await expect(page.getByRole("button", { name: "安全取消" })).toHaveCount(0);
  outcome = "online";
  await page.clock.runFor(10_100);
  await expect(page.getByRole("heading", { name: "恢复连接并已完成" })).toBeVisible();
  await expect(page.getByText(/暂时无法刷新/)).toHaveCount(0);
  expect(writes).toBe(0);
});

test("媒体目录手动刷新有忙碌、无变化和失败保留旧结果的反馈", async ({ page }) => {
  await installMobileFixtures(page);
  const gate = Promise.withResolvers<void>();
  const overview = { roots: [], activeJobs: [], recentJobs: [], configuredPath: "/fixture-media", inventorySource: "filesystem" };
  let reads = 0;
  await page.route("**/api/v1/assets/overview", async route => {
    reads++;
    if (reads === 2) await gate.promise;
    return reads >= 3 ? route.fulfill({ status: 503, json: { detail: "读取目录状态失败" } }) : route.fulfill({ json: overview });
  });
  await page.goto("/library/assets");
  await expect(page.getByText("/fixture-media")).toBeVisible();
  await page.getByRole("button", { name: "刷新状态" }).click();
  try {
    const pending = page.getByRole("button", { name: "刷新中…" });
    await expect(pending).toBeDisabled();
    await expect(pending).toHaveAttribute("aria-busy", "true");
  } finally {
    gate.resolve();
  }
  await expect(page.getByText("已核对，目录状态无变化")).toBeVisible();
  await page.getByRole("button", { name: "刷新状态" }).click();
  await expect(page.getByText("读取目录状态失败")).toBeVisible();
  await expect(page.getByText("/fixture-media")).toBeVisible();
});

test("等待回执时返回上个筛选，不把接单结果贴到新页面", async ({ page }) => {
  await installMobileFixtures(page);
  const gate = Promise.withResolvers<void>();
  let writes = 0;
  let receiptReads = 0;
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 1, inventoryBlocked: 0, scope: { subscriptionId: "sub-1", season: 1, episode: 2 },
    counts: { all: 1, waiting: 1, processing: 0, review: 0, unavailable: 0 },
    items: [{ subscriptionId: "sub-1", season: 1, episode: 2, title: "验收剧",
      taskId: "gap-2", group: "waiting", canSearch: true, reason: "等待补搜", searches: [] }],
  } }));
  await page.route("**/api/v1/subscriptions/gaps/refresh", async route => {
    writes++;
    await gate.promise;
    return route.fulfill({ json: { acceptedCount: 1, jobId: "job:old-gap-scope" } });
  });
  await page.route("**/api/v1/jobs/job%3Aold-gap-scope", route => {
    receiptReads++;
    return route.fulfill({ json: { state: "succeeded" } });
  });
  const entry = "/subscriptions/gaps?subscriptionId=sub-1&season=1&episode=2";
  await page.goto(entry);
  await page.getByRole("button", { name: "待补搜 1" }).click();
  await page.getByRole("button", { name: "补搜本集", exact:true }).click();
  await page.getByRole("button", { name: "开始补搜" }).click();
  const received = page.waitForResponse(response => response.url().endsWith("/gaps/refresh"));
  try {
    await expect.poll(() => writes).toBe(1);
    await page.goBack();
    await expect(page).toHaveURL(new RegExp("/subscriptions/gaps\\?subscriptionId=sub-1&season=1&episode=2$"));
  } finally {
    gate.resolve();
  }
  await received;
  await expect(page.getByRole("link", { name: "查看本轮补搜" })).toHaveCount(0);
  await expect(page.getByText("已为 1 集登记补搜")).toHaveCount(0);
  expect(receiptReads).toBe(0);
  expect(writes).toBe(1);
});

test("首次无法读取任务时可主动重试，已清理明确给出结果", async ({ page }: { page: Page }) => {
  await installMobileFixtures(page);
  let status = 503;
  await page.route("**/api/v1/jobs/job%3Amissing-detail", route =>
    route.fulfill({ status, json: { detail: "未读取到任务" } }));
  await page.goto("/jobs/job%3Amissing-detail");
  await expect(page.getByText("未读取到任务")).toBeVisible();
  status = 404;
  await page.getByRole("button", { name: "重新读取" }).click();
  await expect(page.getByText("任务不存在或已被清理")).toBeVisible();
  await expect(page.getByRole("link", { name: "返回任务中心" })).toBeVisible();
});
