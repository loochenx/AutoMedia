// Opt-in integration test: real Go handlers + synthetic SQLite + built UI.
// No user profile, provider, external API mock, production data, or cloud writes.
import assert from "node:assert/strict";
import { chromium, expect } from "@playwright/test";
const origin = process.argv[2];
assert.equal(new URL(origin).hostname,"127.0.0.1");
const browser=await chromium.launch({headless:true,args:["--disable-background-networking"]});
try {
  for (const width of [1440,390]) {
    const context=await browser.newContext({viewport:{width,height:850}});
    const writes=[], errors=[];
    await context.route("**/*",route=>{
      const req=route.request(),u=new URL(req.url());
      if(u.origin!==origin)return route.abort();
      if(req.method()!=="GET" && req.method()!=="HEAD" && u.pathname!=="/api/v1/auth/login")writes.push(req.method()+" "+u.pathname);
      return route.continue();
    });
    const page=await context.newPage();
    page.on("pageerror",e=>errors.push(e.message));
    await page.goto(origin+"/jobs/inbox");
    await page.getByLabel("用户名",{exact:true}).fill("automedia");
    await page.getByLabel("密码",{exact:true}).fill("automedia");
    await page.getByRole("button",{name:"登录",exact:true}).click();
    const inbox=page.getByRole("region",{name:"人工待办"});
    await expect(inbox.getByRole("listitem")).toHaveCount(2);
    await expect(inbox.getByRole("link",{name:"选择资源"})).toBeVisible();
    await expect(inbox.getByText("转存核对",{exact:true})).toBeVisible();
    await page.getByRole("button",{name:"通知",exact:true}).click();
    await page.getByRole("button",{name:"待我处理 · 全部 2 项"}).click();
    await inbox.getByRole("link",{name:"核对原转存"}).click();
    await expect(page.getByText("原转存账号未核实，请在原 115 账号查看下载记录。")).toBeVisible();
    await expect(page.getByRole("button",{name:"重新读取原目录"})).toHaveCount(0);
    await page.getByRole("link",{name:"返回待办",exact:true}).click();
    await expect(inbox.getByRole("listitem")).toHaveCount(2);
    await page.goto(origin+"/jobs/decisions/transfer%3Atr_orphan1");
    await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
    await page.getByRole("link",{name:"查看获取记录",exact:true}).click();
    await expect(page.getByText("原分享已失效或取消。这次获取已结束，没有关联任务，无需处理。")).toBeVisible();
    await page.getByText("批次标识",{exact:true}).click();
    await expect(page.locator("code").getByText("tr_orphan1",{exact:true})).toBeVisible();
    await page.getByRole("link",{name:"返回获取记录",exact:true}).click();
    await page.getByRole("combobox",{name:"状态"}).selectOption("failed");
    const history=page.getByRole("region",{name:"获取记录列表"});
    await expect(history.getByRole("listitem")).toHaveCount(5);
    await history.getByRole("listitem").filter({has:page.getByText("Y",{exact:true})}).getByRole("link").click();
    await expect(page.getByText("这次获取已结束，没有关联任务，无需处理。")).toBeVisible();
    await page.reload();
    await expect(page.getByRole("button",{name:/重新读取原目录|重试|取消任务/})).toHaveCount(0);
    await page.getByRole("link",{name:"返回获取记录",exact:true}).click();
    await expect(page.getByRole("combobox",{name:"状态"})).toHaveValue("failed");
    assert.deepEqual(writes,[]);assert.deepEqual(errors,[]);
    console.log(width+"px: inbox, notice count, manual 115 check without network, backlink, old bookmark, record, history filter, reload, zero writes passed");
      console.log("AM_REAL_BROWSER_SCENARIO inbox:"+width);
    await context.close();
  }
} finally { await browser.close(); }
