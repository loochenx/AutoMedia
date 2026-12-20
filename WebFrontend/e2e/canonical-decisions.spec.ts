import {expect,test} from "@playwright/test";
import {installMobileFixtures} from "./mobileFixtures";

test("同一个待办从两个范围进入；刷新不写入；过期和已解决状态不再允许提交",async({page})=>{
  await installMobileFixtures(page);
  const writes:string[]=[];
  const queries:string[]=[];
  const row={id:"media:one",kind:"media",ownerId:"one",itemId:null,title:"测试 · S01E03",
    subscriptionId:"sub-a",season:1,episode:3,reason:"source_choice",updatedAt:"revision-1",cursor:"c-1"};
  let resolved=false;
  page.on("request",r=>{if(r.url().includes("/api/v1/") && ["POST","PATCH","DELETE","PUT"].includes(r.method()))writes.push(r.url());});
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,functions:{},modules:{},queue:{}}}));
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>{
    const p=new URL(r.request().url()).searchParams;
    const hit=!resolved&&(!p.has("decisionId")||p.get("decisionId")===row.id);
    queries.push(p.toString());
    return r.fulfill({json:{items:hit?[row]:[],total:hit?1:0,nextCursor:null,asOf:"now"}});
  });
  await page.route("**/api/v1/tasks/one/candidates",r=>r.fulfill({json:[{
    id:"c",title:"本集候选",transferType:"magnet",linkCheckApplicable:false,
  }]}));
  await page.goto("/jobs?view=reviews");
  await expect(page).toHaveURL(/\/jobs\/inbox\?scope=resources/);
  await expect(page.getByRole("link",{name:"资源待确认"})).toHaveCount(0);
  const link=page.locator('a[data-decision-id="media:one"]');
  await expect(link).toHaveCount(1);
  const href=await link.getAttribute("href");
  await page.getByLabel("待办范围").selectOption("all");
  await expect(link).toHaveAttribute("href",href!);
  await link.click();
  await expect(page.getByRole("heading",{name:"选择资源 · 测试 · S01E03"})).toBeVisible();
  await page.reload();
  await page.getByRole("button",{name:"选择资源",exact:true}).click();
  await expect(page.getByRole("dialog",{name:"确认获取所选资源"})).toBeVisible();
  await page.getByRole("button",{name:"取消",exact:true}).click();
  expect(writes).toEqual([]);
  row.updatedAt="revision-2";
  await page.reload();
  await expect(page.getByRole("link",{name:"查看最新待办"})).toBeVisible();
  await expect(page.getByRole("button",{name:"选择资源"})).toHaveCount(0);
  await page.getByRole("link",{name:"查看最新待办"}).click();
  await expect(page.getByRole("button",{name:"选择资源"})).toBeVisible();
  resolved=true;
  await page.reload();
  await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
  expect(queries.some(q=>new URLSearchParams(q).get("decisionId")===row.id)).toBe(true);
  expect(writes).toEqual([]);
});

test("原下载旧书签先核对订阅与集；不自动访问云盘或原下载目录",async({page})=>{
  await installMobileFixtures(page);
  await page.clock.install();
  const providerReads:string[]=[];
  const row={id:"media:one",kind:"media",ownerId:"one",itemId:null,title:"测试 · S01E03",
    subscriptionId:"sub-a",season:1,episode:3,reason:"original_transfer",updatedAt:"r1",cursor:"c1"};
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{decisionInbox:true,decisionDeepLinks:true,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/subscriptions/sub-a",r=>r.fulfill({json:{id:"sub-a",kind:"tv",tmdbId:10,episodes:[{season:1,episode:3,taskId:"one"}]}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({json:{items:[row],total:1,nextCursor:null,asOf:"now"}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)one$/i,r=>r.fulfill({json:{id:row.id,
    domainTaskId:row.ownerId,subscriptionId:"sub-a",episode:3,season:1,kind:"media_pipeline",title:"测试",state:"failed",error:{code:"transfer_timeout"}}}));
  await page.route("**/api/v1/tasks/*/transfer-files*",r=>{providerReads.push(r.request().url());return r.fulfill({json:{files:[]}});});
  await page.goto("/subscriptions/sub-a?episode=1x8&action=check-transfer&task=one");
  await expect(page.getByText("这项待办已结束或无法对应到本集")).toBeVisible();
  await page.goto("/subscriptions/sub-a?episode=1x3&action=check-transfer&task=one");
  await expect(page.getByRole("button",{name:"核对原下载目录"})).toBeVisible();
  await expect(page).toHaveURL(/jobs\/decisions\//);
  await page.reload();
  await expect(page.getByRole("button",{name:"核对原下载目录"})).toBeVisible();
  expect(providerReads).toEqual([]);
  await page.getByRole("button",{name:"核对原下载目录"}).click();
  await expect(page.getByText(/本次仅核对原目录/)).toBeVisible();
  await page.clock.fastForward(17000);
  await page.evaluate(() => {
    window.dispatchEvent(new Event("offline"));
    window.dispatchEvent(new Event("online"));
    window.dispatchEvent(new Event("focus"));
  });
  await page.clock.runFor(500);
  expect(providerReads).toHaveLength(1);
  expect(providerReads[0]).toContain("verify=true");
});

test("复制原生工作台链接不能改换分组或用过期快照打开编辑器",async({page})=>{
  await installMobileFixtures(page);
  const rows=[{id:"import:run-a:g1",kind:"import",ownerId:"run-a",itemId:"g1",title:"分组一",
    reason:"needs_identification",updatedAt:"current",cursor:"cursor"}];
  const domainReads:string[]=[];
  await page.route("**/api/v1/reviews/inbox?*",r=>r.fulfill({json:{items:rows,total:rows.length,nextCursor:null,asOf:"now"}}));
  await page.route("**/api/v1/temp-import/**",r=>{domainReads.push(r.request().url());return r.fulfill({json:{}});});
  for(const [group,stamp] of [["g2","current"],["g1","old"]]){
    await page.goto("/library/import?"+new URLSearchParams({run:"run-a",group,status:"needs_identification",pending:"import:run-a:g1",decisionAt:stamp}));
    await expect(page.getByRole("link",{name:"查看最新待办"})).toBeVisible();
  }
  rows.length=0;
  await page.reload();
  await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
  expect(domainReads).toEqual([]);
});
