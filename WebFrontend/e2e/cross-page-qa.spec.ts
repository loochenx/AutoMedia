import { expect, test } from "@playwright/test";
import { existingSubscription, installMobileFixtures } from "./mobileFixtures";

test("缺集分组定位长列表中的分集，返回还原分组、筛选与焦点", async ({page}) => {
  await installMobileFixtures(page);
  const items = [181,182].map(episode => ({
    subscriptionId:"sub-1", title:"将夜", season:1, episode, group:"waiting",
    searches:[], requiresDecision:false, reason:"等待补搜可用资源",
  }));
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({json:{
    total:2, items, inventoryBlocked:0, counts:{all:2,waiting:2,unavailable:0,review:0,processing:0},
  }}));
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({json:{
    ...existingSubscription, episodes:Array.from({length:220}, (_,i) => ({
      season:1, episode:i+1, status:"waiting_resource", taskId:String(i+1), inventoryState:"missing", aired:true,
      resourceWait:{reason:"no_verified_resource"},
    })),
  }}));
  await page.goto("/subscriptions/gaps?filter=waiting");
  await page.locator("summary").filter({hasText:"将夜"}).click();
  const title = page.getByRole("link",{name:"S01E182"});
  expect((await title.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await title.click();
  const target = page.locator('[data-episode="1x182"]');
  await expect(target).toBeFocused();
  await expect(target).toBeInViewport();
  await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(target).toBeInViewport();
  await expect(page.getByRole("button",{name:"全部",exact:true})).toHaveAttribute("aria-pressed","true");
  await page.getByRole("link",{name:"返回缺集管理"}).click();
  await expect(page).toHaveURL(/gaps\?filter=waiting$/);
  await expect(title).toBeFocused();
  await expect(title).toBeInViewport();
  await title.click();
  await expect(target).toBeInViewport();
  await page.goBack();
  await expect(title).toBeFocused();
});

test("旧归档书签保留分区、搜索和游标", async ({page}) => {
  await installMobileFixtures(page);
  await page.goto("/subscriptions/archived?id=sub-1&q=abc&cursor=page2");
  await page.getByRole("link",{name:"返回已归档"}).click();
  await expect(page).toHaveURL(/subscriptions\/archived\?q=abc&cursor=page2$/);
});

test("手机同时应用磁力和 PanSou 只需返回一次", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await installMobileFixtures(page);
  await page.goto("/resources?query=abc");
  await page.getByRole("button",{name:/更多筛选/}).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button",{name:"磁力",exact:true}).click();
  await dialog.getByRole("button",{name:"PanSou",exact:true}).click();
  await dialog.getByRole("button",{name:"查看结果"}).click();
  await expect(page).toHaveURL(/transferType=magnet&provider=pansou/);
  await page.goBack();
  await expect(page).toHaveURL(/resources\?query=abc$/);
});

test("右下角有验证浮钮时仍可点击系统", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await installMobileFixtures(page);
  await page.goto("/resources");
  const nav = page.getByRole("navigation",{name:"底部导航"});
  await expect(nav).toBeVisible();
  await page.evaluate(() => {
    const auth = document.createElement("button");
    auth.textContent = "验证";
    auth.style.cssText = "position:fixed;bottom:8px;right:8px;width:56px;height:56px;z-index:9999";
    document.body.append(auth);
  });
  await nav.getByRole("link",{name:"系统"}).click();
  await expect(page).toHaveURL(/system\/status/);
  await expect(page.getByRole("button",{name:"验证",exact:true})).toBeVisible();
});

test("终态任务不再展示遗留阶段的处理中提示", async ({page}) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/jobs?*", route => route.fulfill({json:{
    items:["succeeded","failed"].map(state => ({id:"job:"+state, state, title:state, kind:"demo",stage:"old_stage"})),
    nextCursor:null,
  }}));
  await page.goto("/jobs/queue?state=done");
  await expect(page.locator(".job-card")).toHaveCount(2);
  await expect(page.locator(".job-list")).not.toContainText("处理中");
});

test("注销 Telegram 先说明同步影响，取消不写入，确认只请求一次", async ({page}) => {
  await installMobileFixtures(page);
  let writes = 0;
  await page.route("**/api/v1/telegram/account", route => route.fulfill({json:{
    configured:true, status:writes ? "logged_out" : "authorized",
  }}));
  await page.route("**/api/v1/telegram/auth/logout", route => {
    expect(route.request().method()).toBe("POST");
    writes++;
    return route.fulfill({json:{}});
  });
  await page.goto("/system/config/telegram");
  const logout = page.getByRole("button",{name:"注销",exact:true});
  await logout.click();
  const dialog = page.getByRole("dialog",{name:"注销 Telegram 账号？"});
  await expect(dialog).toContainText("停止同步资源频道");
  await dialog.getByRole("button",{name:"取消"}).click();
  expect(writes).toBe(0);
  await logout.click();
  await dialog.getByRole("button",{name:"确认注销"}).click();
  await expect(page.getByRole("button",{name:"生成二维码"})).toBeVisible();
  expect(writes).toBe(1);
});
