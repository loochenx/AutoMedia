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
    if(view==="subscriptions") {
      await expect(page.locator(".poster-card").filter({ hasText: "上次文件" })).toHaveAttribute("aria-disabled","true");
      await expect(page.getByRole("link",{name:/上次文件/})).toHaveCount(0);
    }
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

test("搜索会话 × 读取中断：只保留本查询旧结果，返回恢复原查询，重试不触发写入", async ({page}) => {
  await installMobileFixtures(page);
  await page.clock.install();
  let failing = false, revision = 1;
  const reads: string[] = [], writes: string[] = [];
  page.on("request", req => {
    if (new URL(req.url()).pathname.startsWith("/api/") && req.method() !== "GET") writes.push(req.method());
  });
  await page.route("**/api/v1/storage/resources?*", route => {
    const q = new URL(route.request().url()).searchParams.get("query")!;
    reads.push(q);
    return failing && q !== "起点" ? route.fulfill({status:503, json:{detail:"查询暂不可用"}}) :
      route.fulfill({json:{items:[{id:q, path:"/fixture/"+q+"-"+revision+".mkv", state:"active"}], total:1}});
  });
  await page.goto("/resources/files?query=起点");
  await expect(page.getByText("起点-1.mkv",{exact:true})).toBeVisible();
  const box = page.getByRole("searchbox", {name:"文件或目录"});
  await box.focus(); await box.fill("新"); await box.fill("新词"); await box.press("Enter");
  await page.clock.fastForward(250);
  await expect(page.getByText("新词-1.mkv",{exact:true})).toBeVisible();
  failing=true;
  await refreshRead(page);
  const stale=page.getByRole("status").filter({hasText:"更新失败，显示上次结果"});
  await expect(stale).toBeVisible();
  await expect(page.getByRole("button",{name:"查看文件详情"})).toBeDisabled();
  await box.fill("其他"); await page.clock.fastForward(250);
  await expect(page.getByRole("alert").filter({hasText:"查询暂不可用"})).toBeVisible();
  await expect(page.getByText("新词-1.mkv",{exact:true})).toHaveCount(0);
  // A previous errored cache is not authorization to show stale rows after a scope switch.
  await page.goBack(); await expect(box).toHaveValue("新词");
  await page.clock.fastForward(250);
  await expect(page.getByRole("alert").filter({hasText:"查询暂不可用"})).toBeVisible();
  failing=false; revision=2;
  await page.getByRole("button",{name:"重试",exact:true}).click();
  await expect(page.getByText("新词-2.mkv",{exact:true})).toBeVisible();
  await page.goBack(); await expect(box).toHaveValue("起点");
  await page.clock.fastForward(250);
  expect(writes).toEqual([]);
  expect(reads).not.toContain("新");
});
