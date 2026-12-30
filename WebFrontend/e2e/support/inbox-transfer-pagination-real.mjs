// Real built UI / Go handlers / synthetic SQLite. No remote access or mutation.
import assert from "node:assert/strict";
import { chromium, expect } from "@playwright/test";
const origin=process.argv[2];
assert.equal(new URL(origin).hostname,"127.0.0.1");
const browser=await chromium.launch({headless:true,args:["--disable-background-networking"]});
try {
  for (const width of [1440,390]) {
    const context=await browser.newContext({viewport:{width,height:850}});
    const writes=[],errors=[];
    await context.route("**/*",route=>{
      const req=route.request(),u=new URL(req.url());
      if (u.origin!==origin) return route.abort();
      if (req.method()!=="GET" && req.method()!=="HEAD" && u.pathname!=="/api/v1/auth/login") writes.push(req.method()+" "+u.pathname);
      return route.continue();
    });
    const page=await context.newPage();
    page.on("pageerror",e=>errors.push(e.message));
    await page.goto(origin+"/jobs/inbox");
    await page.getByLabel("用户名",{exact:true}).fill("automedia");
    await page.getByLabel("密码",{exact:true}).fill("automedia");
    await page.getByRole("button",{name:"登录",exact:true}).click();
    const inbox=page.getByRole("region",{name:"人工待办"});
    const entries=inbox.locator("a[data-decision-id]");
    await expect(entries).toHaveCount(40);
    await expect(inbox.getByText(/共 54 项/)).toBeVisible();
    await page.getByRole("button",{name:"通知",exact:true}).click();
    await page.getByRole("button",{name:"待我处理 · 全部 54 项"}).click();
    // Navigate from last item on page one to first item on page two.
    await entries.last().click();
    await expect(page.getByText("转存结果尚未确认，请勿重复提交。")).toBeVisible();
    await page.getByRole("button",{name:"下一项",exact:true}).click();
    await expect(page).toHaveURL(/\/resources\/transfers\/tr_new_39\?/);
    await expect(page.getByText("转存结果尚未确认，请勿重复提交。")).toBeVisible();
    await page.getByRole("link",{name:"返回待办",exact:true}).click();
    await expect(page).toHaveURL(/after=40/);
    await expect(entries).toHaveCount(14);
    // The old unknown failure is past LIMIT 50; a canonical deep link and
    // pre-fix owner bookmark must both open its actual held transfer.
    await entries.filter({hasText:"核对原转存"}).last().waitFor();
    await inbox.locator('a[data-decision-id="transfer:tr_orphan2"]').click();
    await expect(page).toHaveURL(/\/resources\/transfers\/tr_orphan2\?/);
    await expect(page.getByText("转存结果尚未确认，请勿重复提交。")).toBeVisible();
    await expect(page.getByText("原转存账号未核实，请在原 115 账号查看下载记录。")).toBeVisible();
    await expect(page.getByRole("button",{name:"重新读取原目录"})).toHaveCount(0);
    await page.getByRole("link",{name:"返回待办",exact:true}).click();
    await expect(entries).toHaveCount(14);
    await page.getByRole("link",{name:"回到待办首页",exact:true}).click();
    await expect(entries).toHaveCount(40);
    await inbox.getByRole("button",{name:"加载更多",exact:true}).click();
    await expect(entries).toHaveCount(54);
    assert.equal(await entries.evaluateAll(els=>new Set(els.map(e=>e.dataset.decisionId)).size),54);
    await page.goto(origin+"/jobs/decisions/job%3Aord_legacy");
    await expect(page).toHaveURL(/\/resources\/transfers\/tr_orphan2\?.*pending=job%3Aord_legacy/);
    await expect(page.getByText("转存结果尚未确认，请勿重复提交。")).toBeVisible();
    await page.reload();
    await expect(page.getByText("转存结果尚未确认，请勿重复提交。")).toBeVisible();
    assert.deepEqual(writes,[]);assert.deepEqual(errors,[]);
    console.log(width+"px: 54 decisions, notification/list agreement, page boundary next/return, load more, old held transfer and job bookmark, zero writes passed");
      console.log("AM_REAL_BROWSER_SCENARIO pagination:"+width);
    await context.close();
  }
} finally { await browser.close(); }
