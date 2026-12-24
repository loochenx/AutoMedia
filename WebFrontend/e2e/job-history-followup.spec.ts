import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const reload of [false, true]) {
  test(`失败记录查看后续成功后返回原列表和原行（${reload ? "详情刷新" : "不刷新"}）`, async ({page}) => {
    await installMobileFixtures(page);
    const base = {kind:"subscription_reconcile", state:"failed", source:"scheduled", stage:"reconcile",
      title:"全部订阅缺集核对", children:[], events:[], relatedTasks:[], canRetry:false, canCancel:false};
    const previous = {...base,id:"job:other",error:{code:"connecttimeout",message:"ConnectTimeout"}};
    const failed = {...base,id:"job:read",error:{code:"readtimeout",message:"ReadTimeout"},
      laterSuccess:{jobId:"job:ok",completedAt:"2026-12-25T00:30:15Z"}};
    const ok = {...base,id:"job:ok",state:"succeeded"};
    const writes: string[] = [];
    page.on("request", req=>{if(req.url().includes("/api/v1/") && req.method()!=="GET") writes.push(req.method());});
    await page.route(/\/api\/v1\/jobs\?/, r => r.fulfill({json:new URL(r.request().url()).searchParams.get("cursor")
      ? {items:[failed],nextCursor:null} : {items:[previous],nextCursor:"page-2"}}));
    await page.route(/\/api\/v1\/jobs\/job(?::|%3A)read$/i, r=>r.fulfill({json:failed}));
    await page.route(/\/api\/v1\/jobs\/job(?::|%3A)ok$/i, r=>r.fulfill({json:ok}));
    const origin="/jobs/queue?state=done&history=all&function=system";
    await page.goto(origin);
    await page.getByRole("button",{name:"加载更多"}).click();
    const row = page.getByRole("article").filter({hasText:"等待响应超时，任务未完成。"}).getByRole("button");
    await expect(page.getByText("连接超时，任务未完成。")).toBeVisible();
    await row.click();
    await expect(page.getByRole("alert")).toContainText("等待响应超时，任务未完成。");
    await page.getByRole("link",{name:"查看后续结果"}).click();
    if(reload) await page.reload();
    await expect(page.getByText("成功",{exact:true})).toBeVisible();
    await page.getByRole("link",{name:"返回任务中心"}).click();
    await expect(page).toHaveURL(new RegExp(origin.replace("?","\\?")+"$"));
    await expect(row).toBeFocused();
    await expect(page.getByRole("button",{name:/处理记录/})).toHaveAttribute("aria-pressed","true");
    expect(writes).toEqual([]);
  });
}

test("直接打开后续任务不虚构历史入口",async({page})=>{
  await installMobileFixtures(page);
  await page.route(/\/api\/v1\/jobs\/job(?::|%3A)ok$/i,r=>r.fulfill({json:{id:"job:ok",title:"后续任务",state:"succeeded",events:[],children:[]}}));
  await page.goto("/jobs/job%3Aok");
  await expect(page.getByRole("heading",{name:"后续任务"})).toBeVisible();
  await expect(page.getByRole("link",{name:"返回任务中心"})).toHaveAttribute("href","/jobs");
});
