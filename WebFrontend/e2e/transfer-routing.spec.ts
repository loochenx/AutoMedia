import {expect,test} from "@playwright/test";
import {installMobileFixtures} from "./mobileFixtures";

test("E182 连续刷新与返回只保留一份核实结果",async({page})=>{
  await installMobileFixtures(page);
  const id="media:r3-e182", writes:string[]=[];
  const job={id,domainTaskId:"r3-e182",kind:"media_pipeline",module:"media",state:"waiting_user",stage:"failed",functionLabel:"转存",source:"subscription",
    progress:{current:3,total:11,percent:27,unit:"阶段"},
    subscriptionId:"sub-1",season:1,episode:182,title:"一念永恒 E182",watchReason:"record",
    historicalTransfer:true,transferState:"failed",pipelineState:"failed",events:[],
    error:{code:"identity_original_transfer_review",message:"原转存可能已提交，请核对原请求的接收记录和文件"}, deliveryHeld:true, deliveryHoldReason:"原转存可能已提交，请核对原请求的接收记录和文件"};
  await page.route(/\/api\/v1\/jobs\/media(?:%3A|:)r3-e182$/i,r=>r.fulfill({json:job}));
  await page.route("**/api/v1/jobs?*",(r)=>r.fulfill({json:{items:[job]}}));
  await page.route("**/transfer-facts",r=>r.fulfill({json:{scope:"request",submission:"accepted",cloud:"unknown",reason:"response",fileIdentity:"unknown",inventory:"missing"}}));
  await page.route("**/transfer-observations",r=>r.fulfill({json:{availability:"unbound"}}));
  page.on("request",r=>{if(r.method()!=="GET"&&r.url().includes("/api/")) writes.push(r.url());});
  await page.goto("/jobs/queue?state=watch");
  const row=page.getByRole("button",{name:/一念永恒 E182/});
  const card=page.locator("article.job-card").filter({has:row});
  await expect(card.locator(".job-metadata")).toHaveText("转存 · 订阅");
  await expect(card.locator(".job-progress-note, progress")).toHaveCount(0);
  await expect(row).toBeVisible(); await expect(page.getByText(/请核对原请求的接收记录和文件/)).toHaveCount(0);
  await row.click();
  const facts=page.getByRole("region",{name:"核实结果"});
  await expect(facts).toHaveCount(1); await expect(page.getByText(/请核对原请求的接收记录和文件/)).toHaveCount(0);
  for(let i=0;i<3;i++){
    await page.getByRole("button",{name:"刷新本地记录"}).click();
    await expect(page.getByText("已刷新本地记录，未查询 115")).toBeVisible();
    await expect(facts).toHaveCount(1);
    await expect(facts.getByText("缺集",{exact:true})).toBeVisible();
  }
  await page.reload();await expect(facts).toHaveCount(1);
  await page.getByRole("link",{name:"返回任务中心"}).click();await expect(row).toBeVisible();
  await row.click();await expect(facts).toHaveCount(1);
  expect(writes).toEqual([]);
});

test("同一集的订阅、缺集、批次共用本地证据；旧批次不能借用新请求",async({page})=>{
  await installMobileFixtures(page);
  const task="fixture-e184", title="斗罗大陆2：绝世唐门", batch="batch184", writes:string[]=[], reads:string[]=[];
  const ep={season:1,episode:184,taskId:task,watchReason:"record",status:"failed",aired:true,inventoryState:"missing",deliveryHeld:true,deliveryHoldReason:"原转存可能已提交，请核对原请求的接收记录和文件"};
  await page.route("**/api/v1/subscriptions/show-r3",r=>r.fulfill({json:{id:"show-r3",title,tmdbId:938501,kind:"tv",season:1,enabled:true,
    episodes:[ep],tasks:[],expectedCount:1,presentCount:0,missingCount:1,inventoryState:"current"}}));
  await page.route("**/api/v1/subscriptions/gaps?*",r=>r.fulfill({json:{total:1,inventoryBlocked:0,counts:{all:1,protected:1},outcomes:[],
    items:[{...ep,title,subscriptionId:"show-r3",group:"protected",reason:"已有转存记录，未重新提交",requiresDecision:false,canSearch:false,searches:[]}]}}));
  await page.route(/\/api\/v1\/transfers\/(?:batch184|old184)$/,r=>r.fulfill({json:{state:"failed",summary:{subscriptionRequests:1,subscriptionDelivered:0,files:0,upgradeRequests:0},items:[],upgradeMembers:[],
    linked:[{id:task,state:"failed",season:1,episode:184,failure_code:"other_task_failure"}]}}));
  await page.route(u=>decodeURIComponent(u.pathname)==="/api/v1/jobs/media:"+task+"/transfer-facts",r=>{
    const url=new URL(r.request().url()); reads.push(url.href);
    const linked=url.searchParams.get("batch")!=="old184";
    return r.fulfill({json:linked?{scope:"request",submission:"accepted",reason:"response",cloud:"completed",
      cloudObservedAt:"2026-12-25T00:00:00Z",linkedTransferId:batch,fileIdentity:"unknown",inventory:"missing"}:
      {scope:"no_linked_request",submission:"unknown",reason:"unconfirmed",cloud:"unknown",linkedTransferId:null,fileIdentity:"unknown",inventory:"missing"}});
  });
  page.on("request",r=>{if(r.url().includes("/api/")&&(r.method()!=="GET"||r.url().includes("transfer-observations"))) writes.push(r.url());});
  for(const path of ["/subscriptions/show-r3?ep=waiting","/subscriptions/gaps?filter=protected","/resources/transfers/batch184","/resources/transfers/old184"]){
    const before=reads.length; await page.goto(path);
    const open=page.getByText("查看本集状态",{exact:true});await expect(open).toBeVisible();
    expect(reads.length).toBe(before); await expect(page.getByText(/请核对原请求的接收记录和文件/)).toHaveCount(0); await open.click();
    if(path.endsWith("old184")){
      await expect(page.getByRole("region",{name:"订阅交付"}).getByRole("listitem")).toContainText("本批次未见入库回执");
      await expect(page.getByText("任务执行失败，未交付")).toHaveCount(0);
      await expect(page.getByText("本集当前任务已不关联此批次。")).toBeVisible();
      await expect(page.getByRole("region",{name:"核实结果"})).toHaveCount(0);
    } else {
      const area=page.getByRole("region",{name:"核实结果"});await expect(area).toHaveCount(1);
      await expect(area.locator("dd")).toHaveCount(4);
      await expect(area.locator("dd").nth(0)).toHaveText("115 已受理");
      await expect(area.locator("dd").nth(1)).toContainText("已完成");
      await expect(area.locator("dd").nth(2)).toHaveText("归属未确认");await expect(area.locator("dd").nth(3)).toHaveText("缺集");
      await expect(area.getByRole("button")).toHaveCount(0);
    }
    expect(reads.length).toBe(before+1);
    expect(new URL(reads[before]).searchParams.get("batch")).toBe(path.startsWith("/resources/transfers/") ? path.split("/").at(-1) : null);
  }
  expect(writes).toEqual([]);
});

test("退避的检索和同步不能冒充正在执行", async ({page}) => {
  await installMobileFixtures(page);
  const jobs = [
    {id:"resource-fetch:backoff", title:"PanSou 检索 · 示例动画", stage:"fetch", kind:"pansou_candidate_fetch", functionLabel:"检索"},
    {id:"telegram-sync:backoff", title:"Telegram 增量同步 · 频道", stage:"sync", kind:"telegram_sync", functionLabel:"同步与索引"},
  ].map(job => ({...job, state:"waiting_retry", nextRunAt:"2099-09-01T00:00:00Z", source:"system", events:[]}));
  await page.route("**/api/v1/jobs?*", route => route.fulfill({json:{items:jobs}}));
  for (const job of jobs) {
    await page.route(url => decodeURIComponent(url.pathname) === "/api/v1/jobs/"+job.id, route => route.fulfill({json:job}));
  }
  await page.goto("/jobs/queue?state=waiting");
  for (const job of jobs) {
    const card=page.locator("article.job-card").filter({hasText:job.title});
    await expect(card).toContainText("待重试"); await expect(card).toContainText("重试时间");
    await expect(card).not.toContainText(/检索中|同步中|处理中/);
    await card.getByRole("button").click();
    await expect(page.locator(".detail-hero")).toHaveText("待重试");
    await page.getByRole("link",{name:"返回任务中心"}).click();
    await expect(card).toBeVisible();
  }
});
