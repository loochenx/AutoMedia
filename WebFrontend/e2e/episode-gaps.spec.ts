import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("按集补搜并管理新增的来源", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 1, searchable: 1, inventoryBlocked: 0,
    counts: { all: 1, unavailable: 1, waiting: 0, review: 0, processing: 0 },
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2, taskId: "one",
      group: "unavailable", reason: "已查的渠道暂未找到本集资源", canSearch: true,
      firstSeenAt: null, nextSearchAt: null, searches: [] }],
  } }));
  await page.route("**/api/v1/subscriptions/gaps/refresh", route => route.fulfill({ json: { jobId: "refresh" } }));
  await page.goto("/subscriptions/gaps");
  const request = page.waitForRequest("**/api/v1/subscriptions/gaps/refresh");
  await page.getByRole("button", { name: "深度补搜", exact: true }).click();
  expect((await request).postDataJSON()).toEqual({ taskIds: ["one"], deep: true });
  await page.route("**/api/v1/external-sources", route => route.fulfill({ json: [] }));
  await page.goto("/config?tab=sources");
  await page.getByRole("button", { name: "添加来源" }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("核对缺集时显示独立渠道回执与换源建议", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 1, searchable: 0, inventoryBlocked: 0,
    counts: { all: 1, unavailable: 0, waiting: 0, review: 1, processing: 0 },
    outcomes: [{ source: "rss", name: "测试频道", indexed: 1, delivered: 0 },
      { source: "telegram", name: null, indexed: 1, delivered: 3 }],
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2, taskId: "one",
      group: "review", reason: "原转存清单确认缺少本集，换源需确认", canSearch: false,
      alternatives: [{ source: "rss", resolution: "1080p", kind: "magnet" }],
      firstSeenAt: null, nextSearchAt: null, searches: [] }],
  } }));
  await page.goto("/subscriptions/gaps");
  await expect(page.getByText("推荐来源 · RSS / Atom 1080p 磁力")).toBeVisible();
  await expect(page.getByRole("button", { name: "全部补搜" })).toBeDisabled();
  await page.getByText("渠道补集效果").click();
  await expect(page.getByRole("row", { name: /测试频道.*1 集.*0 集/ })).toBeVisible();
  await expect(page.getByRole("row", { name: /Telegram.*1 集.*3 集/ })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("没有缺集时也能按需核查已入库编号", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 0, searchable: 0, inventoryBlocked: 0, items: [], outcomes: [],
    counts: { all: 0, unavailable: 0, waiting: 0, review: 0, processing: 0 },
  } }));
  const offsets: string[] = [];
  await page.route("**/api/v1/subscriptions/gaps/numbering-audit?*", route => {
    const offset = new URL(route.request().url()).searchParams.get("offset")!;
    offsets.push(offset);
    return route.fulfill({ json: { total: 31, items: [{ taskId: "old", title: "将夜",
      declaredSeason: 2, outputSeason: 1, episode: offset === "0" ? 1 : 31 }] } });
  });
  await page.goto("/subscriptions/gaps");
  await expect(page.getByText("暂无已确认的缺集")).toBeVisible();
  expect(offsets).toEqual([]);
  await page.getByText("已入库编号核查").click();
  await expect(page.getByText("原编号 S02E01 · 入库 S01E01")).toBeVisible();
  await expect(page.getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/jobs/media%3Aold");
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText("原编号 S02E31 · 入库 S01E31")).toBeVisible();
  expect(offsets).toEqual(["0", "30"]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("缺集列表缩减后从旧页码一键返回现有结果", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => {
    const offset = new URL(route.request().url()).searchParams.get("offset");
    return route.fulfill({ json: {
      total: 1, searchable: 1, inventoryBlocked: 0,
      counts: { all: 1, unavailable: 1, waiting: 0, review: 0, processing: 0 },
      items: offset === "0" ? [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2, taskId: "one",
        group: "unavailable", reason: "尚未找到本集资源", canSearch: true, searches: [] }] : [],
    } });
  });
  await page.goto("/subscriptions/gaps?offset=60");
  await expect(page.getByText("本页已无缺集")).toBeVisible();
  await expect(page.getByText("第 3 / 1 页 · 共 1 条")).toHaveCount(0);
  await page.getByRole("button", { name: "返回第一页" }).click();
  await expect(page.getByText("将夜 · S01E02")).toBeVisible();
});
