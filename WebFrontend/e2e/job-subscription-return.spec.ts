import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function fixtures(page: Page) {
  await installMobileFixtures(page);
  const jobs = [67, 68].map(episode => ({id:"media:sample-"+episode, domainTaskId:"sample-"+episode,
    subscriptionId:"sample-series",season:1,episode,title:"示例剧 S01E"+episode,kind:"media_pipeline",
    state:"waiting_user",pipelineState:"awaiting_selection",watchReason:"no_selectable_source",
    canCancel:episode === 68,canRetry:false,events:[],children:[],relatedTasks:[]}));
  await page.route(/\/api\/v1\/jobs\?/, r => r.fulfill({json: new URL(r.request().url()).searchParams.has("cursor")
    ? {items:jobs.slice(1),nextCursor:null} : {items:jobs.slice(0,1),nextCursor:"second"}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3a)sample-(67|68)$/i, r =>
    r.fulfill({json:jobs.find(j=>r.request().url().endsWith("-"+j.episode))}));
  await page.route("**/api/v1/subscriptions/sample-series", r => r.fulfill({json:{
    id:"sample-series",title:"示例剧",kind:"tv",tmdbId:42,episodes:jobs.map(j=>({
      season:1,episode:j.episode,taskId:j.domainTaskId,watchReason:j.watchReason,inventoryState:"missing",airState:"due",
    })),tasks:[],
  }}));
  const writes:string[]=[];
  page.on("request",r=>{if (r.url().includes("/api/v1/") && r.method()!=="GET") writes.push(r.method());});
  return writes;
}

for (const [episode, origin] of [[67,"/jobs?state=watch"],[68,"/jobs/queue?state=watch&function=search"]] as const) {
  test(`E${episode}：订阅返回原任务、展开项、队列筛选与原行，兼容刷新、前进后退`,async({page})=>{
    const writes=await fixtures(page);
    await page.goto(origin);
    if(episode===68) await page.getByRole("button",{name:"加载更多"}).click();
    const row=page.getByRole("button",{name:new RegExp("示例剧 S01E"+episode)});
    await row.click();
    const jobUrl=page.url();
    const open=page.getByRole("link",{name:"查看订阅",exact:true});
    if(episode===68) await page.getByText("更多操作",{exact:true}).click();
    await open.click();
    const card=page.locator('[data-episode="1x'+episode+'"]');
    await expect(card).toBeFocused();
    await page.reload();
    await expect(card).toBeFocused();
    await page.goBack();
    await expect(page).toHaveURL(jobUrl);
    await expect(open).toBeFocused();
    await page.goForward();
    await expect(card).toBeFocused();
    await page.getByRole("link",{name:"返回任务详情"}).click();
    await expect(page).toHaveURL(jobUrl);
    await expect(open).toBeFocused();
    await page.reload();
    await expect(open).toBeFocused();
    await page.getByRole("link",{name:"返回任务中心"}).click();
    await expect(page).toHaveURL(new URL(origin, jobUrl).href);
    await expect(row).toBeFocused();
    expect(writes).toEqual([]);
  });
}

test("普通订阅和独立书签不伪造任务来源；从订阅查看任务不形成往返死循环",async({page})=>{
  const writes=await fixtures(page);
  await page.goto("/subscriptions/sample-series?episode=1x67");
  await expect(page.getByRole("link",{name:"返回我的订阅"})).toBeVisible();
  await page.locator('[data-episode="1x67"]').getByRole("link",{name:"查看任务"}).click();
  await page.getByRole("link",{name:"查看订阅",exact:true}).click();
  await expect(page.getByRole("link",{name:"返回我的订阅"})).toBeVisible();
  await expect(page.getByRole("link",{name:"返回任务详情"})).toHaveCount(0);
  await page.goto("/subscriptions/sample-series?episode=1x68&fromArchived=1&returnTo=%2Foutside");
  await expect(page.getByRole("link",{name:"返回已归档"})).toHaveAttribute("href",/^\/subscriptions\/archived\?/);
  expect(writes).toEqual([]);
});

for (const [filter,label] of [
  ["fromArchived=1","返回已归档"], ["fromLibrary=sample&library_kind=tv","返回媒体详情"],
  ["gapOrigin=subscriptionId%3Dsample-series%26season%3D1%26episode%3D67%26filter%3Dwaiting","返回缺集管理"],
] as const) {
  test(`从${label}的订阅进入本集任务再回订阅不覆盖已有上游`, async({page})=>{
    const writes=await fixtures(page);
    await page.goto("/subscriptions/sample-series?episode=1x67&"+filter);
    const back=page.getByRole("link",{name:label});
    const href=await back.getAttribute("href");
    await page.locator('[data-episode="1x67"]').getByRole("link",{name:"查看任务"}).click();
    await page.getByRole("link",{name:"查看订阅",exact:true}).click();
    await page.reload();
    await expect(back).toHaveAttribute("href",href!);
    await expect(page.locator('[data-episode="1x67"]')).toBeFocused();
    await expect(page.getByRole("link",{name:"返回任务详情"})).toHaveCount(0);
    expect(writes).toEqual([]);
  });
}

test("重载后从任务返回缺集的第二行记录，并展开其分组",async({page})=>{
  const writes=await fixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*",r=>r.fulfill({json:{total:2,inventoryBlocked:0,
    counts:{all:2,protected:2},outcomes:[],items:[67,68].map(episode=>({subscriptionId:"sample-series",title:"示例剧",
      season:1,episode,taskId:"sample-"+episode,group:"protected",reason:"来源不可选",watchReason:"no_selectable_source",canSearch:false,requiresDecision:false,searches:[]}))}}));
  await page.goto("/subscriptions/gaps?filter=protected");
  await page.locator("summary").filter({hasText:"示例剧"}).click();
  const row=page.getByRole("article",{name:/E68/}).getByRole("link",{name:"查看任务记录"});
  await row.click();
  await page.getByText("更多操作",{exact:true}).click();
  await page.getByRole("link",{name:"查看订阅",exact:true}).click();
  await page.reload();
  await page.getByRole("link",{name:"返回任务详情"}).click();
  await page.getByRole("link",{name:"返回缺集管理"}).click();
  await expect(row).toBeFocused();
  expect(writes).toEqual([]);
});

test("第二页人工待办经任务和订阅，刷新仍返回原页的原待办而不是第一项",async({page})=>{
  const writes=await fixtures(page);
  const rows=[67,68,69].map(episode=>({id:"media:sample-"+episode, ownerId:"sample-"+episode,kind:"media",
    title:"示例剧 S01E"+episode,season:1,episode,subscriptionId:"sample-series",reason:"original_transfer",
    transferReview:"record",updatedAt:"v1",cursor:"cursor-"+episode}));
  const flags={decisionInbox:true,decisionDeepLinks:true};
  await page.route("**/api/v1/notifications",r=>r.fulfill({json:{...flags,unread:0,items:[],conditions:[]}}));
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{...flags,functions:{},modules:{},queue:{}}}));
  await page.route("**/api/v1/reviews/inbox?*",r=>{
    const q=new URL(r.request().url()).searchParams; const id=q.get("decisionId");
    const later=!!q.get("cursor");
    return r.fulfill({json:{items:id?rows.filter(x=>x.id===id):later?rows.slice(1):rows.slice(0,1),
      total:3,nextCursor:!id&&!later?"cursor-67":null,asOf:"now"}});
  });
  await page.route(/\/api\/v1\/jobs\/media(?::|%3a)sample-68$/i,r=>r.fulfill({json:{...rows[1],
    kind:"media_pipeline",domainTaskId:"sample-68",state:"failed",error:{code:"provider_unconfirmed"},transferType:"share",events:[]}}));
  await page.goto("/jobs/inbox"); await page.getByRole("button",{name:"加载更多"}).click();
  const link=page.locator('a[data-decision-id="media:sample-68"]');
  await link.click();
  await page.getByRole("dialog").getByRole("link",{name:"查看任务详情"}).click();
  const open=page.getByRole("link",{name:"查看订阅",exact:true});
  await expect(open).toHaveCount(1);
  if(!await open.isVisible()) await page.getByText("更多操作",{exact:true}).click();
  await open.click();await page.reload();
  await page.getByRole("link",{name:"返回任务详情"}).click();
  await expect(open).toBeFocused();
  await page.getByRole("link",{name:"返回待办",exact:true}).click();
  await expect(page).toHaveURL(/\/jobs\/inbox\?.*after=cursor-67/);
  await expect(link).toBeFocused();
  expect(writes).toEqual([]);
});
