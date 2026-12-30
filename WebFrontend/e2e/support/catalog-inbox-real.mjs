// Opt-in real Go + SQLite fixture: catalog, inbox and transfer history.
import assert from "node:assert/strict";
import { chromium, expect } from "@playwright/test";
const origin = process.argv[2];
assert.equal(new URL(origin).hostname, "127.0.0.1");
const browser = await chromium.launch({headless:true,args:["--disable-background-networking"]});
try {
  for (const width of [1440, 390, 320]) {
    const context = await browser.newContext({viewport:{width,height:850}});
    const writes=[], errors=[];
    try {
      await context.route("**/*",route => {
        const req=route.request(), url=new URL(req.url());
        if (url.origin!==origin) return route.abort();
        if (!["GET","HEAD"].includes(req.method()) && url.pathname!=="/api/v1/auth/login") {
          writes.push(req.method()+" "+url.pathname);
          return route.abort();
        }
        return route.continue();
      });
      const page = await context.newPage();
      page.on("pageerror",e=>errors.push(e.message));
      await page.goto(origin+"/subscriptions/gaps");
      await page.getByLabel("用户名",{exact:true}).fill("automedia");
      await page.getByLabel("密码",{exact:true}).fill("automedia");
      await page.getByRole("button",{name:"登录",exact:true}).click();
      const gap=page.locator("article.gap-row");
      await expect(gap).toHaveCount(1);
      await expect(gap.getByText("旧版转存结果未核实，不会重复补集",{exact:true})).toBeVisible();
      await expect(gap.getByRole("button",{name:/补搜|重新提交/})).toHaveCount(0);
      await page.goto(origin+"/jobs/inbox");
      const inbox=page.getByRole("region",{name:"人工待办"});
      await expect(inbox.locator("a[data-decision-id]")).toHaveCount(1);
      await inbox.locator('a[data-decision-id="transfer:unresolved"]').click();
      await expect(page.getByText("原转存账号未核实，请在原 115 账号查看下载记录。")).toBeVisible();
      await expect(page.getByRole("button",{name:"重新读取原目录"})).toHaveCount(0);
      await page.goto(origin+"/jobs/decisions/transfer%3Aclosed");
      await expect(page.getByText("这项待办已结束或不再需要处理")).toBeVisible();
      await page.getByRole("link",{name:"查看获取记录",exact:true}).click();
      await expect(page).toHaveURL(/\/resources\/transfers\/closed/);
      assert.deepEqual(writes,[]);
      assert.deepEqual(errors,[]);
      console.log(width+"px: historical gap read-only, no invented task, unknown transfer preserved, expired record history-only, zero writes.");
      console.log("AM_REAL_BROWSER_SCENARIO catalog:"+width);
    } finally { await context.close(); }
  }
} finally { await browser.close(); }
