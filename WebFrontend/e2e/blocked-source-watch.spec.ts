import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("待核实记录和旧选源入口显示确切拦截原因，只能刷新本地候选", async ({page}) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  const record = {id:"media:case", domainTaskId:"case", subscriptionId:"sub-1", season:1, episode:2,
    title:"示例剧 S01E02", state:"waiting_resource", pipelineState:"awaiting_selection", kind:"media_pipeline",
    updatedAt:"2026-12-21T10:00:00Z", watchReason:"no_selectable_source", canCancel:true,
    events:[], children:[], relatedTasks:[]};
  await page.route("**/api/v1/notifications", r => r.fulfill({json:{decisionDeepLinks:true,decisionInbox:true,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/jobs/summary", r => r.fulfill({json:{decisionInbox:true,modules:{},functions:{},watchFunctions:{search:0},queue:{}}}));
  await page.route("**/api/v1/jobs?*", r => r.fulfill({json:{items:[record]}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)case$/i, r => r.fulfill({json:record}));
  await page.route("**/api/v1/tasks/case/candidates", r => r.fulfill({json:[
    {id:"c",transferType:"share",title:"已用来源",selectionBlockReason:"同一资源已用于 S01E01，历史清单不完整。无法确认原文件，未重新下载。"},
  ]}));
  await page.route("**/api/v1/tasks/case/candidates/refresh", r => r.fulfill({json:{changed:false}}));
  await page.route("**/api/v1/subscriptions/sub-1", r => r.fulfill({json:{id:"sub-1",tmdbId:9,kind:"tv",title:"示例剧",
    episodes:[{season:1,episode:2,taskId:"case",watchReason:record.watchReason}],tasks:[]}}));
  page.on("request", r => { if (new URL(r.url()).pathname.startsWith("/api/v1/") && r.method()!=="GET") writes.push(new URL(r.url()).pathname); });
  await page.goto("/jobs/queue?state=waiting");
  await page.getByRole("button", {name:/示例剧 S01E02/}).click();
  await page.getByText("查看候选来源",{exact:true}).click();
  await expect(page.getByText(/同一资源已用于 S01E01/)).toBeVisible();
  await expect(page.getByRole("button",{name:"选择资源"})).toHaveCount(0);
  await expect(page.getByText(/请到 115 核对/)).toHaveCount(0);
  expect(writes).toEqual([]);
  await page.getByRole("button",{name:"从本地资源库刷新"}).click();
  await expect(page.getByText("仍无可选来源，未重新下载")).toBeVisible();
  expect(writes).toEqual(["/api/v1/tasks/case/candidates/refresh"]);
  await page.goto("/subscriptions/sub-1?episode=1x2&task=case&action=candidates");
  await expect(page).toHaveURL(/\/jobs\/media(?:%3A|:)case/i);
  await expect(page.getByText("查看候选来源",{exact:true})).toBeVisible();
});

test("损坏的旧任务保留只读原因，不提供必败的刷新或选源操作", async ({page}) => {
  await installMobileFixtures(page);
  const writes: string[] = [];
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)broken$/i, r => r.fulfill({json:{
    id:"media:broken", domainTaskId:"broken", subscriptionId:"sub-1", title:"旧任务", state:"waiting_user",
    kind:"media_pipeline", pipelineState:"awaiting_selection", season:1, episode:2,
    watchReason:"no_selectable_source", events:[], children:[], relatedTasks:[],
  }}));
  await page.route("**/api/v1/tasks/broken/candidates", r => r.fulfill({json:[{
    id:"old",title:"旧来源",selectionBlockReason:"任务记录不完整，无法刷新本地来源",selectionBlockCode:"invalid_context",
  }]}));
  page.on("request", r=>{if(r.method()!=="GET" && r.url().includes("/api/v1/")) writes.push(r.url());});
  await page.goto("/jobs/media%3Abroken");
  await page.getByText("查看候选来源", {exact:true}).click();
  await expect(page.getByText("任务记录不完整，无法刷新本地来源")).toBeVisible();
  await expect(page.getByRole("button",{name:"从本地资源库刷新"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"选择资源"})).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("等待列表返回时保留精确任务、筛选和按钮焦点", async ({ page }) => {
  await installMobileFixtures(page);
  const one = {id:"media:wait-1", kind:"media_pipeline", title:"示例剧 S01E01", state:"waiting_resource",
    pipelineState:"waiting_resource", subscriptionId:"sub-1", domainTaskId:"wait-1",
    resourceWait:{reason:"no_verified_resource", nextSearchAt:"2026-12-25T00:42:27Z"}};
  await page.route(/\/api\/v1\/jobs\?/, r => r.fulfill({json:{items:[one], total:1, nextCursor:null}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3a)wait-1$/i, r => r.fulfill({json:one}));
  await page.goto("/jobs/queue?state=waiting&function=search");
  const row = page.getByRole("button",{name:/示例剧 S01E01/});
  await expect(page.getByText(/下次补搜计划/)).toBeVisible();
  await row.click();
  await expect(page.getByText(/下次补搜计划/)).toBeVisible();
  await page.getByRole("link",{name:"返回任务中心"}).click();
  await expect(page).toHaveURL(/\/jobs\/queue\?state=waiting&function=search$/);
  await expect(row).toBeFocused();
  await row.click();
  await page.goBack();
  await expect(row).toBeFocused();
});
