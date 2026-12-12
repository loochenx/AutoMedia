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
