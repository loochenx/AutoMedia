import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("入库回执按原转存汇总，缺集没有回执", async ({ page }) => {
  await installMobileFixtures(page);
  const e = (episode: number) => ({
    season: 1, episode, aired: true, airState: "due",
    inventoryState: episode < 3 ? "present" : "missing",
    status: episode < 3 ? "completed" : "not_in_library",
    ...(episode < 3 ? { deliveryReceipt: { receiptId: `r-${episode}`, verifiedAt: "2026-12-15T07:51:00Z" } } : {}),
  });
  const writes: string[] = [];
  page.on("request", (request) => {
    if (request.url().includes("/api/v1/") && request.method() !== "GET") writes.push(request.url());
  });
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: {
    id: "sub-1", title: "将夜", tmdbId: 42, season: 1, kind: "tv", enabled: true,
    episodes: [e(1), e(2), e(47)], tasks: [], activeTaskCount: 0,
    expectedCount: 3, presentCount: 2, missingCount: 1, inventoryState: "current",
    deliveryBatches: [{ episodes: [{ season: 1, episode: 1 }, { season: 1, episode: 2 }] }],
  } }));
  await page.goto("/subscriptions/sub-1?ep=all");
  const evidence = page.locator('details[aria-label="NAS 入库回执"]');
  await expect(evidence.locator(":scope > summary")).toHaveText("入库回执");
  await evidence.locator(":scope > summary").click();
  await expect(evidence).toContainText("不代表播放器已收录");
  await evidence.getByText("同一次转存 · 2 集", { exact: true }).click();
  await expect(evidence.getByText("S01E01、S01E02", { exact: true })).toBeVisible();
  await expect(page.locator('[data-episode="1x1"]')).toContainText("NAS 回执");
  await expect(page.locator('[data-episode="1x2"]')).toContainText("NAS 回执");
  await expect(page.locator('[data-episode="1x47"]')).not.toContainText("NAS 回执");
  expect(writes).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
