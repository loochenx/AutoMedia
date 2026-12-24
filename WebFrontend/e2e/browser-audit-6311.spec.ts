import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("云端文件到批次按实际文件角色与回执展示，返回原文件焦点", async ({page}) => {
  await installMobileFixtures(page);
  const files = [
    {id:"main",path:"/scope/E06.avi",state:"delivered"},
    {id:"sample",path:"/scope/E06.sample.avi",state:"candidate"},
    {id:"nfo",path:"/scope/info.nfo",state:"candidate"},
    {id:"url",path:"/scope/source.url",state:"candidate"},
  ];
  await page.route("**/api/v1/storage/resources?*",route=>route.fulfill({json:{items:[{...files[0],transfer_id:"batch"}],total:60}}));
  await page.route("**/api/v1/cloud-files/main",route=>route.fulfill({json:{history:[]}}));
  await page.route("**/api/v1/transfers/batch",route=>route.fulfill({json:{work_title:"示例剧",single_season:1,single_episode:6,
    state:"completed",items:files,summary:{files:4,subscriptionRequests:1,subscriptionDelivered:1,upgradeRequests:0},
    linked:[{id:"link",season:1,episode:6,state:"completed",delivery_receipt_id:"receipt"}],upgradeMembers:[]}}));
  await page.goto("/resources/files?query=E06&state=delivered&offset=50");
  await page.getByRole("button",{name:"查看文件详情"}).click();
  await page.getByRole("link",{name:"查看原获取批次"}).click();
  await expect(page.getByRole("heading",{name:"示例剧 · S01E06 · 获取批次"})).toBeVisible();
  await page.locator("details > summary").filter({hasText:"云端文件"}).click();
  for (const label of ["示例或预告片","媒体信息附件","链接附件","已交付，有 STRM 回执"]) await expect(page.getByText(label,{exact:false})).toBeVisible();
  await page.getByRole("link",{name:"返回云端文件"}).click();
  await expect(page).toHaveURL(/files\?query=E06&state=delivered&offset=50$/);
  await expect(page.getByRole("button",{name:"查看文件详情"})).toBeFocused();
});

test("有日志但历史时段早于缓存时不把空结果说成正常", async ({page}) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/logs?*",route=>route.fulfill({json:{oldestEventAt:"2026-12-24T09:00:00Z",newestEventAt:"2026-12-24T10:00:00Z",items:[],nextCursor:null}}));
  await page.goto("/system/logs?since=2026-12-23T09:00:00Z&until=2026-12-23T10:00:00Z");
  await expect(page.getByText("所选时段不在当前日志范围内")).toBeVisible();
  await page.goto("/system/logs?since=2026-12-24T09:05:00Z&until=2026-12-24T09:55:00Z");
  await expect(page.getByText("该时段的现存日志中没有匹配记录")).toBeVisible();
});

test("历史先看失败，全部执行可切换；没有修改和重试", async ({page})=>{
  await installMobileFixtures(page);
  const requests:string[]=[];const writes:string[]=[];
  page.on("request",r=>{if(r.method()!=="GET" && r.url().includes("/api/v1/")) writes.push(r.method());});
  await page.route("**/api/v1/jobs?*",route=>{
    requests.push(new URL(route.request().url()).searchParams.get("states") || "");
    return route.fulfill({json:{items:[],nextCursor:null}});
  });
  await page.goto("/jobs/queue?state=done");
  await expect(page.getByRole("button",{name:"失败记录",exact:true})).toHaveAttribute("aria-pressed","true");
  await expect.poll(()=>requests.includes("failed")).toBe(true);
  await page.getByRole("button",{name:"全部执行",exact:true}).click();
  await expect.poll(()=>requests.includes("succeeded,cancelled,failed")).toBe(true);
  expect(writes).toEqual([]);
});

test("跨模块重新进入从顶部开始，浏览器返回保留原滚动位置", async ({ page }) => {
  await installMobileFixtures(page);
  await page.goto("/resources");
  await page.getByRole("heading", {name:"资源检索"}).waitFor();
  // Ensure a scrollable viewport even when all fixture lists are empty.
  await page.addStyleTag({content:"body { min-height: 2500px !important; }"});
  const nav = page.getByRole("navigation", {name:page.viewportSize()!.width < 768 ? "底部导航" : "主导航"});
  await page.evaluate(() => window.scrollTo(0, 450));
  await expect.poll(()=>page.evaluate(()=>window.scrollY)).toBeGreaterThan(300);
  await nav.getByRole("link", {name:"任务"}).click();
  await expect(page).toHaveURL(/\/jobs/);
  await expect.poll(()=>page.evaluate(()=>window.scrollY)).toBe(0);
  await page.goBack();
  await expect(page).toHaveURL(/\/resources$/);
  await expect.poll(()=>page.evaluate(()=>window.scrollY)).toBeGreaterThan(300);
  await nav.getByRole("link", {name:"任务"}).click();
  await nav.getByRole("link", {name:"资源"}).click();
  await expect(page).toHaveURL(/\/resources$/);
  await expect.poll(()=>page.evaluate(()=>window.scrollY)).toBe(0);
});

test("同名原始资源在可见证据完全相同时仍有独立、稳定的来源条目", async ({page})=>{
  await installMobileFixtures(page);
  const row = {
    title:"同一原始发布标题", compactDisplayName:"同一作品", displayName:"同一作品",
    providers:["telegram"], sourceCount:1, linkState:"unchecked", transferType:"share",
    structuredKind:"tv", latestPublishedAt:"2026-12-24T08:00:00Z",
  };
  const a = {...row,id:"id-a",shareURL:"https://115.example.invalid/s/a"};
  const b = {...row,id:"id-b",shareURL:"https://115.example.invalid/s/b"};
  let reverse = true;
  await page.route("**/api/v1/resources?*", route=>route.fulfill({json:{
    items:reverse?[b,a]:[a,b], nextCursor:null,total:2
  }}));
  await page.route("**/api/v1/resources/id-a",route=>route.fulfill({json:{...a,origins:[],mediaBindings:[],validationEvents:[]}}));
  await page.route("**/api/v1/resources/id-b",route=>route.fulfill({json:{...b,origins:[],mediaBindings:[],validationEvents:[]}}));
  await page.goto("/resources");
  for (const [id, rank] of [["id-a",1],["id-b",2]] as const) {
    await expect(page.locator(`[data-poster-id="${id}"]`)).toContainText(`同一原始发布标题 · 来源条目 ${rank}`);
  }
  reverse = false;
  await page.reload();
  await expect(page.locator('[data-poster-id="id-a"]')).toContainText("来源条目 1");
  await expect(page.locator('[data-poster-id="id-b"]')).toContainText("来源条目 2");
  await page.locator('[data-poster-id="id-b"]').click();
  await expect(page).toHaveURL(/\/resources\/id-b(?:\?|$)/);
  await page.getByRole("link",{name:"返回资源检索"}).click();
  await page.locator('[data-poster-id="id-a"]').click();
  await expect(page).toHaveURL(/\/resources\/id-a(?:\?|$)/);
});
