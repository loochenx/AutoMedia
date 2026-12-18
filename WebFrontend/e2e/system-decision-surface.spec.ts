import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("11 个配置分区可直接进入；诊断按需读取，浏览不触发账号测试或保存", async ({ page }) => {
  await installMobileFixtures(page);
  const requests: string[] = [];
  const mutations: string[] = [];
  page.on("request", req => {
    const path = new URL(req.url()).pathname;
    if (!path.startsWith("/api/")) return;
    requests.push(path);
    if (req.method() !== "GET") mutations.push(req.method() + " " + path);
  });
  await page.route("**/api/v1/drives/115/risk-status", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/external-sources", route => route.fulfill({json:[]}));
  await page.route("**/api/v1/player-subscriptions", route => route.fulfill({json:{
    name:"fixture",username:"fixture",enabled:true,allowRemove:false,tokenLifetimeDays:30,
  }}));
  await page.route("**/api/v1/telegram/index/status", route => route.fulfill({json:{
    jobId:"example-run",state:"completed",channels:[],bodyLinkCount:281,rawLink:"sensitive.invalid/token",
  }}));
  for (const [tab, ready] of [
    ["115","家庭 115"], ["player","复制地址"], ["pansou","PanSou"], ["sources","添加来源"],
    ["telegram","Telegram 资源账号"], ["channels","频道白名单"], ["bot","Telegram Bot"],
    ["paths","115 网盘目录"], ["network","出站代理"], ["resources","PanSou 检索"], ["retention","作业记录"],
  ]) {
    await test.step(tab, async () => {
      await page.goto("/config?tab="+tab);
      await expect(page.locator(".config-panel").getByText(ready,{exact:true}).first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    });
  }
  await page.goto("/config?tab=channels");
  const diagnostics = page.getByRole("link",{name:"查看索引诊断"});
  await expect(diagnostics).toBeVisible();
  await expect(page.getByText("正文命中")).toHaveCount(0);
  expect(requests.filter(path => path.startsWith("/api/v1/telegram/access-codes"))).toEqual([]);
  await diagnostics.click();
  await expect(page).toHaveURL(/\/manage\?view=logs&diagnostic=telegram-index/);
  await expect(page.getByRole("region",{name:"最近一次频道索引"}).getByText("281")).toBeVisible();
  await expect(page.getByText(/sensitive\.invalid/)).toHaveCount(0);
  await page.getByRole("link",{name:"返回资源频道"}).click();
  await expect(page).toHaveURL(/tab=channels/);
  expect(mutations).toEqual([]);
});
