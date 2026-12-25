import { test, expect } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

for (const legacy of [true, false]) {
  test(`渠道命中不代替逐集状态 · ${legacy ? "旧回执" : "范围回执"}`, async ({ page }) => {
    await installMobileFixtures(page);
    const writes: string[] = [];
    page.on("request", r => { if (r.method() !== "GET" && r.url().includes("/api/v1/")) writes.push(r.method()); });
    const history = "检索渠道有返回，未核实到具体分集";
    const work = {kind:"search", state:"succeeded", jobId:"channel-search",
      updatedAt:"2026-12-25T00:00:00Z", result:legacy ? "检索到资源，待核对匹配" : history,
      ...(!legacy ? {resultScope:"channels"} : {})};
    const wait = {reason:"no_verified_resource", nextSearchAt:"2026-12-26T00:00:00Z"};
    const key = "gap-scope-two";
    await page.route("**/api/v1/subscriptions/sub-1",r => r.fulfill({json:{
      ...existingSubscription, episodes:[
        {season:1,episode:1,status:"completed",inventoryState:"present",airState:"due",
          deliveryReceipt:{verifiedAt:"2026-12-18T06:42:51Z"}, episodeWork:work},
        {season:1,episode:2,status:"waiting_resource",inventoryState:"missing",airState:"due",
          aired:true,taskId:key,resourceWait:wait,episodeWork:work},
        {season:1,episode:3,status:"awaiting_selection",inventoryState:"missing",airState:"due",
          aired:true,taskId:"confirmed-selection",canSelectCandidate:true,episodeWork:work},
        {season:1,episode:4,status:"waiting_resource",inventoryState:"unknown",airState:"due",
          aired:true,taskId:"unknown",resourceWait:wait,episodeWork:work},
      ]}}));
    await page.route("**/api/v1/jobs/media%3Agap-scope-two",r => r.fulfill({json:{
      id:"media:"+key,kind:"media_pipeline",title:"测试剧 S01E02",state:"waiting_resource",domainTaskId:key,
      subscriptionId:"sub-1",pipelineState:"waiting_resource",resourceWait:wait,episodeWork:work,
      events:[],children:[],relatedTasks:[]}}));
    await page.goto("/subscriptions/sub-1?ep=all");
    const row = (ep:number) => page.locator(`[data-episode="1x${ep}"]`);
    await expect(row(1)).toContainText("NAS 回执");
    await expect(row(2)).toContainText("缺集");
    await expect(row(2)).toContainText("下次补搜计划");
    await expect(row(4)).toContainText("库存待核对");
    await expect(page.getByText(/检索到资源，待核对匹配|检索渠道有返回/)).toHaveCount(0);
    await page.getByRole("button",{name:"需要处理"}).click();
    await expect(row(3)).toBeVisible();
    await expect(row(2)).toHaveCount(0);
    await page.getByRole("button",{name:"全部",exact:true}).click();
    await row(2).getByRole("link",{name:"查看任务"}).click();
    await expect(page.getByRole("heading",{name:"测试剧 S01E02"})).toBeVisible();
    await expect(page.getByText(/^下次补搜计划/)).toBeVisible();
    await expect(page.getByRole("status").filter({hasText:/待核对匹配|渠道有返回/})).toHaveCount(0);
    await page.getByText("执行记录与任务信息").click();
    await expect(page.getByText("上次补搜："+history)).toBeVisible();
    await expect(page.getByRole("button",{name:"选择资源"})).toHaveCount(0);
    expect(writes).toEqual([]);
  });
}
