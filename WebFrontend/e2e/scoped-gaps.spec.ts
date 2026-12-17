import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("媒体详情只跳到可信订阅范围；旧服务未回传范围时不展示全局缺集",async({page})=>{
  await installMobileFixtures(page);
  await page.route("**/api/v1/library/work-42",route=>route.fulfill({json:{
    id:"work-42",tmdbId:42,title:"跨季走查",kind:"tv",subscriptionTracked:true,
    episodes:[{season:2,episode:3,title:"本集",aired:true,status:"not_in_library"}],
    gapScopes:[{subscriptionId:"sub-42",title:"跨季走查",season:2,startEpisode:3}],
  }}));
  let sendScope = true;
  await page.route("**/api/v1/subscriptions/gaps?*",route=>{
    const url=new URL(route.request().url());
    expect(url.searchParams.get("subscriptionId")).toBe("sub-42");
    expect(url.searchParams.get("season")).toBe("2");
    expect(url.searchParams.get("episode")).toBe("3");
    return route.fulfill({json:{
      ...(sendScope ? {scope:{subscriptionId:"sub-42",season:2,episode:3}} : {}),
      total:1,counts:{all:1,waiting:1,unavailable:0,review:0,processing:0},inventoryBlocked:0,outcomes:[],
      items:[{subscriptionId:sendScope?"sub-42":"other",title:sendScope?"跨季走查":"其他作品",season:2,
        episode:3,group:"waiting",reason:"等待候选",canSearch:false,searches:[]}],
    }});
  });
  await page.goto("/library/work-42");
  await page.getByRole("link",{name:"核对本集"}).click();
  await expect(page).toHaveURL(/subscriptionId=sub-42&season=2&episode=3/);
  await expect(page.getByRole("article",{name:/跨季走查/})).toBeVisible();
  sendScope = false;
  await page.reload();
  await expect(page.getByText("无法确认此缺集范围。未展示其他订阅或剧集。")).toBeVisible();
  await expect(page.getByText("其他作品")).toHaveCount(0);
});
