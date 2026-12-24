import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [1440, 390, 320]) {
  test(`等待分集和待核实缺集返回原控件 · ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: width === 1440 ? 900 : 844 });
    await installMobileFixtures(page);
    const writes: string[] = [];
    page.on("request", request => {
      if (request.url().includes("/api/v1/") && request.method() !== "GET") writes.push(request.method());
    });
    const e = (episode: number) => ({ season: 1, episode, aired: true, airState: "due", taskId: "t" + episode,
      inventoryState: "missing", status: "waiting_resource", resourceWait: { reason: "no_verified_resource" } });
    await page.route("**/api/v1/subscriptions/demo", route => route.fulfill({json: {
      id: "demo", title: "示例剧", tmdbId: 123, season: 1, kind: "tv", enabled: true,
      episodes: [e(1), e(2)], tasks: [], activeTaskCount: 0,
      expectedCount: 2, presentCount: 0, missingCount: 2, inventoryState: "current",
    }}));
    await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({json: {
      total: 2, inventoryBlocked: 0, counts: {all:2, protected:2}, outcomes: [],
      items: [65,66].map(episode => ({subscriptionId:"demo",title:"示例剧",season:1,episode,taskId:"t"+episode,
        group:"protected",reason:"来源不可选",watchReason:"no_selectable_source",canSearch:false,requiresDecision:false,searches:[]})),
    }}));
    await page.route("**/api/v1/jobs/media%3A*", route => route.fulfill({json: {
      id: decodeURIComponent(new URL(route.request().url()).pathname.split("/").at(-1)!), kind:"media_pipeline",
      title:"任务记录",state:"waiting_resource",events:[],
    }}));
    await page.goto("/subscriptions/demo?ep=waiting");
    const original = page.locator('[data-episode="1x1"]').getByRole("link",{name:"查看任务"});
    await original.focus();
    await original.press("Enter");
    await page.getByRole("link",{name:"返回订阅"}).click();
    await expect(page).toHaveURL(/subscriptions\/demo\?ep=waiting$/);
    await expect(original).toBeFocused();
    const second = page.locator('[data-episode="1x2"]').getByRole("link",{name:"查看任务"});
    await second.press("Enter");
    await page.getByRole("link",{name:"返回订阅"}).waitFor();
    await page.goBack();
    await expect(second).toBeFocused();
    await page.goto("/subscriptions/gaps?filter=protected");
    const summary = page.locator("summary").filter({hasText:"示例剧"});
    await summary.click();
    const record = page.getByRole("article",{name:/E66/}).getByRole("link",{name:"查看任务记录"});
    await record.focus();
    await record.press("Enter");
    await page.getByRole("link",{name:"返回缺集管理"}).click();
    await expect(page).toHaveURL(/subscriptions\/gaps\?filter=protected$/);
    await expect(record).toBeFocused();
    await expect(record).toBeInViewport();
    expect(writes).toEqual([]);
  });
}
