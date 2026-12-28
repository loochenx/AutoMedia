import { expect, test, type Page } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

const old = {id:"synthetic-entry",path:"/fixture/上次文件.mkv",state:"protected",version:1,
  ownership:"system",canRestore:true,canKeep:true};
const refreshRead = async (page:Page) => {
  // Application's stale/reconnect entry point; no private cache or test hook.
  await page.clock.fastForward(16_000);
  await page.evaluate(() => window.dispatchEvent(new Event("offline")));
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
};

for (const view of ["subscriptions","files","transfers","recycle"] as const) {
  test(view+"：已有结果 → 读取失败（只读）→ 一次手动重试恢复，不重放写操作",async({page})=>{
    await installMobileFixtures(page);
    await page.clock.install();
    let mode: "original"|"failure"|"updated"="original";
    const calls:string[]=[], writes:string[]=[];
    page.on("request", req=>{ if(req.url().includes("/api/v1/") && !["HEAD","GET"].includes(req.method())) writes.push(req.method()); });
    await page.route(view==="subscriptions" ? "**/api/v1/subscriptions" : "**/api/v1/storage/resources?*",route=>{
      calls.push(route.request().method());
      if(mode==="failure") return route.fulfill({status:503,json:{detail:"读取暂不可用"}});
      return route.fulfill({json:view==="subscriptions" ? [{...existingSubscription,title:mode==="original"?"上次文件.mkv":"新文件.mkv"}] :
        {items:[mode==="original"?old:{...old,path:"/fixture/新文件.mkv",version:2,canRestore:false}],total:1}});
    });
    const target=view==="subscriptions"?"/subscriptions":"/resources/"+view;
    await page.goto(target);
    await expect(page.getByText("上次文件.mkv",{exact:true})).toBeVisible();
    if(view==="recycle") await page.getByRole("button",{name:"恢复旧版"}).click();
    if(view==="files") await page.getByRole("button",{name:"查看文件详情"}).click();
    mode="failure";
    await refreshRead(page);
    const banner = page.getByRole("status").filter({hasText:"更新失败，显示上次结果"});
    await expect(banner).toBeVisible();
    await expect(page.getByText("上次文件.mkv",{exact:true})).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    if(view==="files") await expect(page.getByRole("button",{name:"查看文件详情"})).toBeDisabled();
    if(view==="recycle") await expect(page.getByRole("button",{name:"恢复旧版"})).toBeDisabled();
    if(view==="transfers") await expect(page.getByRole("link",{name:"查看批次详情"})).toHaveCount(0);
    if(view==="subscriptions") await expect(page.getByRole("button",{name:/上次文件/})).toBeDisabled();
    // A later network bounce is not permission to replay a failed read.
    await refreshRead(page);
    expect(calls).toEqual(["GET","GET"]);
    mode="updated";
    await banner.getByRole("button",{name:"重试"}).click();
    await expect(page.getByText("新文件.mkv",{exact:true})).toBeVisible();
    await expect(page.getByText("上次文件.mkv",{exact:true})).toHaveCount(0);
    await expect(page.getByRole("dialog")).toHaveCount(0);
    if(view==="recycle") await expect(page.getByRole("button",{name:"恢复旧版"})).toHaveCount(0);
    await expect(page).toHaveURL(new RegExp(target+"$"));
    expect(calls).toEqual(["GET","GET","GET"]);
    expect(writes).toEqual([]);
  });
}

test("首次加载失败、查询变更和权限失效均不显示上一组文件",async({page})=>{
  await installMobileFixtures(page);
  await page.clock.install();
  let status=503;
  await page.route("**/api/v1/storage/resources?*",route=>
    route.fulfill({status,json:status===200?{items:[old],total:1}:{detail:"本次请求失败 "+status}}));
  await page.goto("/resources/files");
  const retry=page.getByRole("button",{name:"重试",exact:true});
  await expect(page.getByRole("alert").filter({hasText:"本次请求失败 503"})).toBeVisible();
  await expect(page.getByText("更新失败，显示上次结果")).toHaveCount(0);
  status=200; await retry.click();
  await expect(page.getByText("上次文件.mkv",{exact:true})).toBeVisible();
  status=403; await refreshRead(page);
  await expect(page.getByRole("alert").filter({hasText:"本次请求失败 403"})).toBeVisible();
  await expect(page.getByText("上次文件.mkv",{exact:true})).toHaveCount(0);
  status=503; await retry.click();
  await expect(page.getByRole("alert").filter({hasText:"本次请求失败 503"})).toBeVisible();
  await expect(page.getByText("上次文件.mkv",{exact:true})).toHaveCount(0);
  status=200; await retry.click();
  await expect(page.getByText("上次文件.mkv",{exact:true})).toBeVisible();
  status=503; await page.getByRole("searchbox").fill("其他目录");
  await expect(page.getByText("上次文件.mkv",{exact:true})).toHaveCount(0);
  await page.clock.fastForward(250);
  await expect(page.getByRole("alert").filter({hasText:"本次请求失败 503"})).toBeVisible();
});
