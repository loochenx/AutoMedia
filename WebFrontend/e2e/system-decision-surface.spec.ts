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
    name:"fixture",username:"fixture",runtimeStatus:"unavailable",storedEnabled:true,storedAllowRemove:false,enabled:false,allowRemove:false,tokenLifetimeDays:30,
  }}));
  await page.route("**/api/v1/telegram/index/status", route => route.fulfill({json:{
    jobId:"example-run",state:"completed",channels:[],bodyLinkCount:281,rawLink:"sensitive.invalid/token",
  }}));
  for (const [tab, ready] of [
    ["115","家庭 115"], ["player","暂不支持从播放器添加或取消订阅，也不能在这里断开播放器登录。"], ["pansou","PanSou"], ["sources","添加来源"],
    ["telegram","Telegram 资源账号"], ["channels","频道白名单"], ["bot","Telegram Bot"],
    ["paths","115 网盘目录"], ["network","HTTP 代理"], ["resources","PanSou 检索"], ["retention","作业记录保留期"],
  ]) {
    await test.step(tab, async () => {
      await page.goto("/config?tab="+tab);
      await expect(page.locator(".config-panel").getByText(ready,{exact:true}).first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      await expect(page.locator(".config-panel .panel")).toHaveCount(1);
      await expect(page.locator(".config-panel .panel .panel, .config-panel .form-section")).toHaveCount(0);
    });
  }
  await page.goto("/config?tab=channels");
  const diagnostics = page.getByRole("link",{name:"查看索引诊断"});
  await expect(diagnostics).toBeVisible();
  await expect(page.getByText("正文命中")).toHaveCount(0);
  expect(requests.filter(path => path.startsWith("/api/v1/telegram/access-codes"))).toEqual([]);
  await diagnostics.click();
  await expect(page).toHaveURL(/\/system\/logs\?diagnostic=telegram-index/);
  await expect(page.getByRole("region",{name:"最近一次频道索引"}).getByText("281")).toBeVisible();
  await expect(page.getByText(/sensitive\.invalid/)).toHaveCount(0);
  await page.getByRole("link",{name:"返回资源频道"}).click();
  await expect(page).toHaveURL(/\/system\/config\/channels/);
  expect(mutations).toEqual([]);
});

for (const width of [1680, 390]) test(`系统页面不渲染重复内容，风险与阻塞指引仍可操作（${width}px）`, async ({ page }) => {
  test.skip(page.viewportSize()?.width !== 1440, "两种视口基于一个桌面项目运行，无需重复覆盖");
  await page.setViewportSize({ width, height: 900 });
  await installMobileFixtures(page);
  const effects: string[] = [];
  page.on("request", req => {
    if (new URL(req.url()).pathname.startsWith("/api/v1/") && req.method() !== "GET") effects.push(req.method());
  });
  await page.route("**/api/v1/operations", route => route.fulfill({ json: { items: [
    { id: "subscription.reconcile", group: "media", available: true, schedulable: false },
    { id: "telegram.accesscode.backfill", group: "resources", available: false, requires: "telegram",
      unavailableReason: "Telegram 未登录", schedulable: false },
    { id: "temp.organize", group: "maintenance", danger: true, available: true, schedulable: true,
      enabled: false, cron: "40 4 * * *" },
    { id: "temp.organize.preview", group: "maintenance", danger: false, available: true, schedulable: false },
  ] } }));
  await page.route("**/api/v1/assets/overview", route => route.fulfill({ json: { roots: [] } }));
  await page.goto("/maintenance");
  const organize = page.getByRole("article", { name: "整理 115 临时目录", exact: true });
  await expect(organize.getByText(/淘汰版本移入 115 回收站/)).toBeVisible();
  await expect(page.getByText(/核对库存，检索缺集|补全缺失访问码|会改动文件/)).toHaveCount(0);
  await expect(page.locator(".op-panel .list-row").first()).toHaveCSS("border-top-width","0px");
  await expect(page.getByRole("link", {name:"去登录"})).toHaveAttribute("href", /\/system\/config\/telegram/);
  const apply = organize.getByRole("button", {name:"整理并移入回收站"});
  expect((await apply.boundingBox())!.height).toBeGreaterThanOrEqual(44);
  await apply.click();
  const confirm = page.getByRole("dialog", {name:"整理 115 临时目录",exact:true});
  await expect(confirm.getByText(/清理对应 STRM\/NFO、杂项和空目录。/)).toBeVisible();
  await confirm.getByRole("button",{name:"取消"}).click();
  await expect(apply).toBeFocused();
  expect(effects).toEqual([]);
  await page.goto("/config?tab=sources");
  await page.route("**/api/v1/external-sources", route => route.fulfill({ json: [{
    id:"demo",kind:"rss",name:"演示来源",address:"https://example.invalid/feed",enabled:true,resourceCount:3,tokenConfigured:true,
  }] }));
  await page.reload();
  await expect(page.getByRole("article",{name:"演示来源"})).toBeVisible();
  await expect(page.getByText(/Torznab 按需补搜|已配置密钥/)).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(effects).toEqual([]);
});
