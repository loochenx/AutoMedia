import { expect, test } from "@playwright/test";
import { requestIdV4, serveLanHttp } from "./lanHttp";
import { installMobileFixtures } from "./mobileFixtures";

test("任务主入口优先展示待处理，显式分组不被覆盖", async ({ page }) => {
  await installMobileFixtures(page);
  await page.addInitScript(() => localStorage.setItem("automedia.jobs.state", "running"));
  let failed = 19;
  await page.route("**/api/v1/jobs/summary", route => route.fulfill({ json: {
    functions: { search: { failed, queued: 0, running: 0 } },
  } }));
  await page.goto("/jobs");
  await expect(page.getByRole("button", { name: "待我处理 19" })).toHaveAttribute("aria-pressed", "true");
  await expect(page).toHaveURL(/state=attention$/);
  failed = 0;
  await expect(page.getByRole("button", { name: "待我处理 0" })).toHaveAttribute("aria-pressed", "true");
  failed = 19;
  await page.goto("/jobs?state=running");
  await expect(page.getByRole("button", { name: "进行中 0" })).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", { name: "查看待办" }).click();
  await expect(page).toHaveURL(/state=attention$/);
});

test("缺集行说明处理进度，任务返回保留原筛选和分页", {tag:"@pr-smoke"}, async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 31, searchable: 0, inventoryBlocked: 0,
    counts: { all: 31, unavailable: 0, waiting: 0, review: 31, processing: 0 },
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 31, taskId: "one",
      group: "review", requiresDecision: true, reason: "原转存清单不完整", canSearch: false, firstSeenAt: null, nextSearchAt: null, searches: [] }],
  } }));
  await page.route("**/api/v1/jobs/media%3Aone", route => route.fulfill({ json: {
    id: "media:one", kind: "media_pipeline", title: "将夜 S01E31", state: "failed",
    events: [], children: [], relatedTasks: [],
  } }));
  await page.goto("/subscriptions/gaps?filter=review&offset=30");
  const row = page.getByRole("article", { name: "将夜 S01E31" });
  await expect(row.getByText("待核对", { exact: true })).toBeVisible();
  await expect(row.getByRole("button", { name: "补搜", exact: true })).toHaveCount(0);
  await row.getByRole("link", { name: "处理缺集" }).click();
  await expect(page.getByRole("heading", { name: "将夜 S01E31", level: 1 })).toBeVisible();
  await page.getByRole("link", { name: "返回缺集管理" }).click();
  await expect(page).toHaveURL(/filter=review&offset=30$/);
  await expect(row).toBeVisible();
});

test("局域网 HTTP 批量补搜只处理本页，取消不提交", async ({ page, baseURL }) => {
  const gotoLan = await serveLanHttp(page, baseURL);
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 31, searchable: 31, inventoryBlocked: 0,
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 31, taskId: "last",
      group: "waiting", reason: "等待补搜", canSearch: true, searches: [] }],
    counts: { all: 31, unavailable: 0, waiting: 31, review: 0, processing: 0 },
  } }));
  const requests: {requestId: string}[] = [];
  const receipt = () => ({requestId: requests[0]?.requestId, jobId: "refresh", jobIds: ["refresh"], acceptedCount: 1});
  await page.route("**/api/v1/subscriptions/gaps/refresh", route => {
    requests.push(route.request().postDataJSON());
    return route.fulfill({status: 202, json: receipt()});
  });
  await page.route("**/api/v1/subscriptions/gaps/refresh/*", route =>
    route.fulfill(new URL(route.request().url()).pathname.endsWith("/"+requests[0]?.requestId)
      ? {json: receipt()} : {status: 404, json: {detail: "尚无补搜回执"}}));
  await page.route("**/api/v1/jobs/job%3Arefresh", route => route.fulfill(requests.length
    ? {json: {id: "job:refresh", state: "succeeded", events: [], children: [], relatedTasks: []}}
    : {status: 404, json: {detail: "作业记录不存在"}}));
  await gotoLan("/subscriptions/gaps?filter=waiting&offset=30");
  const open = () => page.getByRole("button", { name: "补搜本页" }).click();
  await open();
  const dialog = page.getByRole("dialog", { name: "补搜本页" });
  await expect(dialog).toContainText("只处理本页可补搜的 1 集");
  await dialog.getByRole("button", { name: "取消", exact: true }).click();
  expect(requests).toEqual([]);
  await open();
  await dialog.getByRole("button", { name: "开始补搜" }).click();
  await expect.poll(() => requests).toEqual([{ deep: false, taskIds: ["last"], requestId: expect.stringMatching(requestIdV4) }]);
  const result = page.getByRole("link", {name:"查看本轮补搜"});
  await expect(result).toHaveAttribute("href", /jobs\/job%3Arefresh\?gapOrigin=/);
  await page.reload();
  await expect(result).toBeVisible();
  expect(requests).toHaveLength(1);
});

test("列表空态一键清筛选，不丢分类上下文或无关参数", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/resources?*", route => {
    const p = new URL(route.request().url()).searchParams;
    return p.get("query") || p.get("provider")
      ? route.fulfill({ json: { items: [], nextCursor: null, total: 0 } })
      : route.fallback();
  });
  await page.goto("/resources?query=abc&provider=telegram&source=bookmark");
  await expect(page.getByText("没有匹配的资源")).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page).toHaveURL(/\/resources\?source=bookmark$/);
  await expect(page.getByText("没有匹配的资源")).toHaveCount(0);
  await page.goto("/subscriptions?status=archived&q=abc");
  await expect(page.getByText("没有匹配的订阅")).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page).toHaveURL(/status=archived$/);
  await page.goto("/jobs?view=logs&level=ERROR&category=search");
  await expect(page.getByRole("heading", { name: "运行日志" })).toBeVisible();
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page).toHaveURL(/\/system\/logs\?level=all$/);
});
