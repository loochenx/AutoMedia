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
