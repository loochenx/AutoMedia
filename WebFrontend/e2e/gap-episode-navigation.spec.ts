import { expect, test, type Page } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

async function installEpisodeNavigation(page: Page) {
  await installMobileFixtures(page);
  let writes = 0;
  const asks: string[] = [];
  page.on("request", request => {
    if (request.method() !== "GET" && new URL(request.url()).pathname.startsWith("/api/v1/")) writes++;
  });
  await page.route("**/api/v1/subscriptions/gaps?*", route => {
    const query = new URL(route.request().url()).searchParams;
    asks.push(query.toString());
    return route.fulfill({ json: {
      scope: { subscriptionId: "sub-1", season: 1, episode: null },
      total: 62, inventoryBlocked: 0, counts: { all: 62, waiting: 62, unavailable: 0, review: 0, processing: 0 },
      items: [181, 182].map(episode => ({
        subscriptionId: "sub-1", title: "定位验收剧", season: 1, episode, group: "waiting",
        searches: [], requiresDecision: false, reason: "等待补搜可用资源",
      })),
    } });
  });
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription,
    episodes: Array.from({ length: 220 }, (_, i) => ({
      season: 1, episode: i + 1, status: "waiting_resource", taskId: String(i + 1),
      inventoryState: "missing", airState: "due", aired: true, resourceWait: { reason: "no_verified_resource" },
    })),
  } }));
  return { asks, writeCount: () => writes };
}

const bookmark = "/subscriptions/gaps?filter=waiting&receipt=job%3Agap-42&offset=30&season=1&subscriptionId=sub-1&extra=ignored";
const matchesScope = (url: URL) => url.pathname === "/subscriptions/gaps"
  && url.searchParams.get("subscriptionId") === "sub-1" && url.searchParams.get("season") === "1"
  && url.searchParams.get("offset") === "30" && url.searchParams.get("filter") === "waiting"
  && url.searchParams.get("receipt") === "job:gap-42" && !url.searchParams.has("extra");

test("缺集书签等价参数顺序不影响 E182 返回时的分组、视口和焦点", async ({ page }) => {
  const fixture = await installEpisodeNavigation(page);
  await page.goto(bookmark);
  const group = page.locator("details").filter({ has: page.locator("summary").getByText(/定位验收剧/) });
  const source = page.getByRole("link", { name: "S01E182", exact: true });
  await group.locator("summary").first().click();
  await source.click();
  const target = page.locator('[data-episode="1x182"]');
  await expect(target).toBeFocused();
  await expect(target).toBeInViewport();

  await page.getByRole("link", { name: "返回缺集管理" }).click();
  await expect(page).toHaveURL(matchesScope);
  await expect(group).toHaveJSProperty("open", true, { timeout: 3000 });
  await expect(source).toBeFocused();
  await expect(source).toBeInViewport();
  expect(fixture.asks).not.toHaveLength(0);
  expect(fixture.asks.every(raw => {
    const p = new URLSearchParams(raw);
    return p.get("subscriptionId") === "sub-1" && p.get("season") === "1"
      && p.get("offset") === "30" && p.get("filter") === "waiting";
  })).toBe(true);
  expect(fixture.writeCount()).toBe(0);
});

test("复制详情时没有历史焦点缓存也返回同一缺集范围，未带来源的直达不虚构范围", async ({ page, context }) => {
  await installEpisodeNavigation(page);
  await page.goto(bookmark);
  await page.locator("summary").filter({ hasText: "定位验收剧" }).click();
  const copied = await page.getByRole("link", { name: "S01E182", exact: true }).getAttribute("href");
  expect(copied).toBeTruthy();

  const fresh = await context.newPage();
  const fixture = await installEpisodeNavigation(fresh);
  await fresh.goto(copied!);
  await expect(fresh.locator('[data-episode="1x182"]')).toBeFocused();
  await fresh.getByRole("link", { name: "返回缺集管理" }).click();
  await expect(fresh).toHaveURL(matchesScope);
  await expect(fresh.locator("summary").filter({ hasText: "定位验收剧" })).toBeVisible();
  await expect(fresh.getByRole("link", { name: "S01E182", exact: true })).toHaveCount(0);

  await fresh.goto("/subscriptions/sub-1?episode=1x182");
  await expect(fresh.locator('[data-episode="1x182"]')).toBeFocused();
  await expect(fresh.getByRole("link", { name: "返回缺集管理" })).toHaveCount(0);
  await fresh.getByRole("link", { name: "返回我的订阅" }).click();
  await expect(fresh).toHaveURL(/\/subscriptions$/);
  expect(fixture.writeCount()).toBe(0);
});

test("常规季有待办时仍展开并聚焦特别篇 S00，直接打开默认返回订阅", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    ...existingSubscription,
    episodes: [
      { season: 0, episode: 3, status: "waiting_resource", taskId: "special-3", inventoryState: "missing",
        airState: "due", aired: true, resourceWait: { reason: "no_verified_resource" } },
      { season: 1, episode: 1, status: "awaiting_selection", taskId: "season1-1", inventoryState: "missing",
        airState: "due", aired: true, canSelectCandidate: true },
    ],
  } }));
  await page.goto("/subscriptions/sub-1?episode=0x3");
  const special = page.locator('[data-episode="0x3"]');
  await expect(special).toHaveCount(1);
  await expect(special).toBeFocused({ timeout: 3000 });
  await expect(special).toBeInViewport();
  await expect(page.locator('[data-episode="1x1"]')).toBeVisible();
  await page.getByRole("link", { name: "返回我的订阅" }).click();
  await expect(page).toHaveURL(/\/subscriptions$/);
});
