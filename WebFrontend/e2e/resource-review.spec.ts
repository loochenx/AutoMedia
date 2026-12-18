import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("资源待确认集中显示人工决策，查看计划不发起获取或替换", async ({ page }) => {
  await installMobileFixtures(page);
  let writeRequests = 0;
  await page.route("**/api/v1/upgrade-*/**", route => {
    if (route.request().method() !== "GET") writeRequests++;
    return route.fallback();
  });
  await page.route("**/api/v1/reviews/page?*", route => {
    const next = new URL(route.request().url()).searchParams.has("cursor");
    return route.fulfill({json: {
      items: next ? [{id:"r-2",item_id:"second-item",run_id:"other-plan",category:"ownership",path:"翻页后仍可见",reason:"ownership"}]
        : [{id:"r-1",item_id:"wash-item",run_id:"auto-plan",category:"version_choice",path:"版本对比示例",reason:"upgrade"}],
      total:2,nextCursor:next ? null : "cursor-page-2",asOf:"2026-12-17T00:00:00Z",
    }});
  });
  await page.route("**/api/v1/jobs?module=media&**", route => route.fulfill({json:{
    items:[
      {id:"media:choose",title:"待选来源示例",module:"media",kind:"media_pipeline",state:"waiting_user",canSelectCandidate:true},
      {id:"media:ordinary",title:"等待限流恢复示例",module:"media",kind:"media_pipeline",state:"waiting_retry",resourceWait:{reason:"link_backoff"}},
    ],
    nextCursor:null,total:1,
  }}));
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs?*", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/upgrade-runs/auto-plan", route => route.fulfill({json:{
    id:"auto-plan", rule_id:"rule-demo", state:"preview", version:1, writesEnabled:true, policy:{kind:"movie",tmdbId:100},
    items:[{id:"wash-item",asset_id:"asset-demo",path:"影片原始版本.strm",
      candidate:null,state:"review",stale:0,reason:"probe_required",version_id:"first"}],
  }}));
  await page.goto("/jobs?view=reviews");
  await expect(page.getByRole("heading", {name:"资源待确认", exact:true})).toBeVisible();
  await expect(page.getByText("待选来源示例")).toBeVisible();
  await expect(page.getByText("等待限流恢复示例")).toHaveCount(0);
  await expect(page.getByText("已显示 2 项 · 共 3 项")).toBeVisible();
  await page.getByRole("group",{name:"更多洗版待办"}).getByRole("button",{name:"加载更多"}).click();
  await expect(page.getByText("翻页后仍可见")).toBeVisible();
  await expect(page.getByText("已显示 3 项 · 共 3 项")).toBeVisible();
  await page.getByRole("listitem").filter({hasText:"版本对比示例"}).getByRole("link", {name:"查看洗版计划"}).click();
  await expect(page).toHaveURL(/item=wash-item/);
  await expect(page.getByText("影片原始版本.strm")).toBeVisible();
  await expect(page.getByRole("button", {name:"打开手动预览"})).toBeVisible();
  await expect(page.getByRole("button", {name:"确认洗版", exact:true})).toHaveCount(0);
  await page.getByRole("link", {name:"返回资源待确认"}).click();
  await expect(page.getByText("版本对比示例")).toBeVisible();
  expect(writeRequests).toBe(0);
});
