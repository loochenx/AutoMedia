import { expect, test } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

const reason = "旧版转存结果未核实，不会重复补集";

test("缺集记录可筛选、可定位；历史日期不完整时区分已入库与已确认播出", async ({ page }) => {
  await installMobileFixtures(page);
  let writes = 0;
  page.on("request", request => {
    if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/")) writes++;
  });
  const gaps = Array.from({ length: 13 }, (_, i) => ({
    subscriptionId: "sub-1", title: "回归剧", season: 1, episode: 57 + i, group: "protected",
    searches: [], canSearch: false, requiresDecision: false, searchTargetId: null, taskId: null, reason,
  }));
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 13, searchable: 0, items: gaps, inventoryBlocked: 0, counts: { all: 13, protected: 13 },
  } }));
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription, title: "回归剧", missingCount: 13, presentCount: 56, expectedCount: 13,
    episodes: [
      ...Array.from({length:56}, (_, i) => ({ season:1, episode:i+1, status:"completed", airState:"unknown", aired:false, inventoryState:"present" })),
      ...gaps.map(({ season, episode }) => ({ season, episode, status:"missing", inventoryState:"missing", aired:true, airState:"due", watchReason:"historical_transfer", functionLabel:reason })),
    ],
  } }));
  await page.goto("/subscriptions/gaps");
  await page.getByRole("button", { name: /转存记录.*13/ }).click();
  await expect(page).toHaveURL(/filter=protected/);
  await page.getByText("回归剧 · 13 集 · 转存记录", {exact:true}).click();
  await page.getByRole("link", { name:"S01E69", exact:true }).click();
  const counts=page.locator(".subscription-counts");
  await expect(counts).toHaveText("已入库56 集缺少13 集已记录分集69 集");
  await expect(page.getByText("已确认播出 13 集，56 集暂无播出日期。")).toBeVisible();
  const card=page.locator('[data-episode="1x69"]');
  await expect(card).toBeFocused();
  await expect(card.getByText("缺集",{exact:true})).toBeVisible();
  await expect(card.getByText(reason)).toBeVisible();
  await expect(card.getByText("未知",{exact:true})).toHaveCount(0);
  await expect(card.getByRole("button")).toHaveCount(0);
  await expect(card.getByRole("link")).toHaveCount(0);
  expect(writes).toBe(0);
});

test("日期齐全时只计已播分集，不把未来一集算入已播或缺集", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription, inventoryState: "current", presentCount: 1, expectedCount: 2, missingCount: 1,
    episodes: [
      { season:1, episode:1, status:"completed", inventoryState:"present", airState:"due", aired:true },
      { season:1, episode:2, status:"missing", inventoryState:"missing", airState:"due", aired:true },
      { season:1, episode:3, status:"not_aired", inventoryState:"missing", airState:"scheduled", aired:false, airDate:"2999-01-01" },
    ],
  } }));
  await page.goto("/subscriptions/sub-1");
  await expect(page.locator(".subscription-counts")).toHaveText("已入库1 集缺少1 集已确认播出2 集");
  await expect(page.getByText(/暂无播出日期/)).toHaveCount(0);
  await expect(page.locator('[data-episode="1x2"]').getByText("未知",{exact:true})).toHaveCount(0);
  await expect(page.locator('[data-episode="1x2"]').getByText("缺集",{exact:true})).toBeVisible();
});
