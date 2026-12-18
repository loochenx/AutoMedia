import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("媒体详情只跳到可信订阅范围；旧服务未回传范围时不展示全局缺集",async({page})=>{
  await installMobileFixtures(page);
  await page.route("**/api/v1/library/work-42",route=>route.fulfill({json:{
    id:"work-42",tmdbId:42,title:"跨季走查",kind:"tv",subscriptionTracked:true,
    episodes:[{season:2,episode:3,title:"本集",airDate:"2000-01-01",aired:true,status:"not_in_library"}],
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

test("媒体追更先选季；归档季只读打开原订阅，不创建或恢复",async({page})=>{
  await installMobileFixtures(page);
  const writes: string[]=[];
  page.on("request", r=>{if(r.method()!=="GET" && r.url().includes("/api/v1/subscriptions")) writes.push(r.method());});
  await page.route("**/api/v1/library/from-library",r=>r.fulfill({json:{
    id:"from-library",tmdbId:673,title:"同名剧",kind:"tv",subscriptionTracked:false,episodes:[],
  }}));
  await page.route("**/api/v1/discovery/tv/673",r=>r.fulfill({json:{
    id:673,title:"同名剧",subscribed:false,seasons:[
      {name:"第 1 季",season:1,episodeCount:5,archivedSubscriptionId:"old-S1"},
      {name:"第 2 季",season:2,episodeCount:4}],
  }}));
  await page.route("**/api/v1/subscriptions/old-S1",r=>r.fulfill({json:{
    id:"old-S1",title:"同名剧",kind:"tv",season:1,tmdbId:673,archivedAt:"2026-01-01",episodes:[],enabled:false,
  }}));
  await page.goto("/library/from-library");
  await page.getByRole("link",{name:"追更订阅"}).click();
  await expect(page.getByLabel("订阅季")).toHaveValue("2");
  await page.getByLabel("订阅季").selectOption("1");
  await page.getByRole("button",{name:"查看归档订阅"}).click();
  await expect(page).toHaveURL(/\/subscriptions\/old-S1\?fromLibrary=from-library/);
  await expect(page.getByRole("button",{name:"恢复订阅"})).toBeVisible();
  await page.getByRole("link",{name:"返回媒体详情"}).click();
  await expect(page).toHaveURL(/\/library\/from-library$/);
  expect(writes).toEqual([]);
});


test("没有播期的任务和缓存不显示缺集或待播出，也不能作为缺集发起操作",async({page})=>{
  await installMobileFixtures(page);
  const writes:string[]=[];
  page.on("request",r=>{ if(r.url().includes("/api/v1/") && r.method()!=="GET") writes.push(r.method()); });
  await page.route("**/api/v1/library/unknown-air",r=>r.fulfill({json:{
    id:"unknown-air",title:"综测",kind:"tv",gapScopes:[{subscriptionId:"sub",title:"综测",season:1,startEpisode:1}],
    episodes:[{season:1,episode:1,title:"仅任务",aired:true,status:"transferring"},
      {season:1,episode:2,title:"未定档",aired:false,airState:"unknown",status:"air_date_unknown"},
      {season:1,episode:3,title:"有日期",aired:false,airState:"scheduled",status:"not_aired"},
      {season:1,episode:4,title:"已在库",aired:false,airState:"unknown",status:"completed"}],
  }}));
  await page.goto("/library/unknown-air");
  for(const title of ["仅任务","未定档"]){
    const row=page.locator(".episode").filter({has:page.getByText(title,{exact:true})});
    await expect(row).toContainText("未入库 · 播期未知");
    await expect(row.getByRole("link")).toHaveCount(0);
  }
  await expect(page.locator(".episode").filter({hasText:"有日期"})).toContainText("待播出");
  await expect(page.locator(".episode").filter({hasText:"已在库"})).toContainText("已入库");
  expect(writes).toEqual([]);
});
