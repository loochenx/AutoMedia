import { expect, test } from "@playwright/test";
import { createGoFixture, loopbackPort } from "./go-fixture.mjs";

test("真实 Go 作业历史按状态与功能查询，不重新执行作业", async ({ browser }) => {
  const fixture = await createGoFixture(await loopbackPort());
  const session = await browser.newContext({
    serviceWorkers:"block", proxy:{server:"http://127.0.0.1:9",bypass:"127.0.0.1"},
  });
  await session.route("**/*", r => new URL(r.request().url()).origin === fixture.origin ? r.continue() : r.abort());
  try {
    await fixture.start();
    await fixture.stop();
    await fixture.seedTerminalJobs([
      {id:"fixture-search-failed",kind:"resource_refresh",status:"failed"},
      {id:"fixture-search-ok",kind:"pack_scan",status:"succeeded"},
      {id:"fixture-sync-failed",kind:"telegram_sync",status:"failed"},
      {id:"fixture-sync-ok",kind:"library_scan",status:"succeeded"},
    ]);
    await fixture.start();
    const page = await session.newPage();
    await page.goto(fixture.origin+"/jobs/queue?state=done");
    await page.getByLabel("用户名",{exact:true}).fill("ci-member");
    await page.getByLabel("密码",{exact:true}).fill("ci-browser-fixture-only");
    await page.getByRole("button",{name:"登录",exact:true}).click();
    const scope = page.getByRole("group",{name:"作业记录范围"});
    const cards = page.locator(".job-list article");
    const functions = page.getByRole("group",{name:"按功能筛选"});
    await expect(scope.getByRole("button",{name:"失败记录",pressed:true})).toBeVisible();
    await expect(cards).toHaveCount(2);
    const requests: string[] = [];
    page.on("request",r=>{
      if (new URL(r.url()).pathname.startsWith("/api/v1/") && r.method()!=="GET") requests.push(r.method()+" "+new URL(r.url()).pathname);
    });
    await functions.getByRole("button",{name:"检索",exact:true}).click();
    await expect(cards).toHaveCount(1);
    await expect(cards).toContainText(["资源刷新"]);
    const response = page.waitForResponse(r=>{
      const url=new URL(r.url());
      return url.pathname==="/api/v1/jobs" && url.searchParams.get("function")==="search"
        && url.searchParams.get("states")==="succeeded,cancelled,failed";
    });
    await scope.getByRole("button",{name:"全部记录",exact:true}).click();
    const res=await response;
    expect(res.ok()).toBe(true);
    expect((await res.json()).items.map((row:{id:string}) => row.id).sort()).toEqual(["fixture-search-failed","fixture-search-ok"]);
    await expect(cards).toHaveCount(2);
    await expect(cards).toContainText(["扫描分享文件","资源刷新"]);
    await expect(functions.getByRole("button",{name:"检索 2",pressed:true})).toBeVisible();
    await expect(scope.getByRole("button",{name:"全部记录",pressed:true})).toBeVisible();
    expect(new URL(page.url()).searchParams.get("function")).toBe("search");
    expect(new URL(page.url()).searchParams.get("history")).toBe("all");
    await functions.getByRole("button",{name:"同步与索引 2",exact:true}).click();
    await expect(cards).toHaveCount(2);
    await expect(cards).toContainText(["媒体库巡检","Telegram 频道同步"]);
    await page.goBack();
    await expect(functions.getByRole("button",{name:"检索 2",pressed:true})).toBeVisible();
    await expect(cards).toContainText(["扫描分享文件","资源刷新"]);
    expect(requests).toEqual([]);
  } finally {
    try { await session.close(); }
    finally { await fixture.dispose(); }
  }
});
