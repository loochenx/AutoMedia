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
