import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function fixture(page: Page) {
  const errors: string[] = [], writes: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", req => { if (!["GET", "HEAD"].includes(req.method())) writes.push(req.method()); });
  await installMobileFixtures(page);
  return { errors, writes };
}
const validEntry = { id: "diag-42", source: "job", stage: "整理", state: "正常" };
const validTask = { id: "task-42", state: "completed", season: 1, episode: 42, updatedAt: "2026-12-28T08:00:00Z" };
for (const history of [false, true]) {
  test((history ? "任务历史" : "关联诊断") + "：200 缺省、空值、错误类型和损坏行仅影响展开区，正常空数组可确认", async ({ page }, testInfo) => {
    const signals = await fixture(page);
    const title = history ? "任务历史" : "关联诊断", field = history ? "items" : "entries";
    const endpoint = history ? "**/api/v1/subscriptions/sub-1/history?*" : "**/api/v1/jobs/panel-test/diagnostics";
    const good = history ? validTask : validEntry;
    const wrap = (value: unknown) => history ? { [field]: value, nextOffset: null } : { [field]: value };
    const badRow = history ? { ...validTask, episodeOutput: { episode: "?", season: 1 } } : { ...validEntry, state: {} };
    const responses = [{}, null, wrap(null), wrap({}), wrap([null, badRow]), wrap([badRow, good]), null, wrap([])];
    let reads = 0;
    await page.route("**/api/v1/jobs/panel-test", route => route.fulfill({ json: {
      id: "panel-test", kind: "fixture", title: "可恢复的测试作业", state: "completed", module: "media", events: [],
    } }));
    await page.route(endpoint, route => route.fulfill({ contentType: "application/json",
      body: JSON.stringify(responses[Math.min(reads++, responses.length - 1)]) }));
    await page.goto(history ? "/subscriptions/sub-1" : "/jobs/panel-test");
    await expect(page.getByText(title, { exact: true })).toBeVisible();
    expect(reads).toBe(0);
    await page.getByText(title, { exact: true }).click();
    const panel = page.locator("details").filter({has: page.locator("summary", {hasText: new RegExp("^"+title+"$")})}).last();
    for (let i = 0; i < responses.length - 1; i++) {
      await expect(panel.getByRole("alert")).toContainText("数据不完整");
      expect(reads).toBe(i + 1);
      await expect(panel.getByText(history ? "暂无任务历史" : "暂无诊断记录")).toHaveCount(0);
      await expect(page.getByText("页面加载失败", { exact: true })).toHaveCount(0);
      if (i === 5) {
        await expect(panel.getByText(history ? /S01E42/ : "diag-42")).toBeVisible();
        await testInfo.attach(title + "-部分记录", { body: await panel.screenshot({path:testInfo.outputPath("partial.png")}), contentType: "image/png" });
      }
      if (i === 6) {
        // A later malformed read cannot reuse the successful partial response.
        await expect(panel.getByText(history ? /S01E42/ : "diag-42")).toHaveCount(0);
        await expect(panel.getByRole("link", {name:"导出脱敏诊断"})).toHaveCount(0);
      }
      await panel.getByRole("button", { name: "重新读取" }).click();
      await expect.poll(() => reads).toBe(i + 2);
    }
    await expect(panel.getByText(history ? "暂无任务历史" : "暂无诊断记录")).toBeVisible();
    await expect(panel.getByRole("alert")).toHaveCount(0);
    expect(signals).toEqual({ errors: [], writes: [] });
  });
}

for (const history of [false, true]) {
  for (const status of [401, 403, 404]) {
    test(`${history ? "历史" : "诊断"}重新读取 ${status} 后不展示之前的数据或操作`, async ({ page }) => {
      const { writes, errors } = await fixture(page);
      const title = history ? "任务历史" : "关联诊断";
      const endpoint = history ? "**/api/v1/subscriptions/sub-1/history?*" : "**/api/v1/jobs/panel-test/diagnostics";
      await page.route("**/api/v1/jobs/panel-test", route => route.fulfill({json:{
        id:"panel-test", kind:"fixture", title:"测试记录", state:"completed", module:"media", events:[],
      }}));
      let reads = 0;
      await page.route(endpoint, route => {
        reads++;
        return reads === 1 ? route.fulfill({json:history
          ? {items:[null, validTask], nextOffset:25} : {entries:[null,validEntry]}})
          : route.fulfill({status, json:{detail:"记录无法读取"}});
      });
      await page.goto(history ? "/subscriptions/sub-1" : "/jobs/panel-test");
      await page.getByText(title,{exact:true}).click();
      const panel=page.locator("details").filter({has:page.locator("summary",{hasText:new RegExp("^"+title+"$")})}).last();
      const row=panel.getByText(history ? /S01E42/ : "diag-42");
      const control=history ? panel.getByRole("navigation",{name:"任务历史分页"}) : panel.getByRole("link",{name:"导出脱敏诊断"});
      await expect(row).toBeVisible(); await expect(control).toBeVisible();
      await panel.getByRole("button",{name:"重新读取"}).click();
      await expect.poll(()=>reads).toBe(2);
      await expect(row).toHaveCount(0); await expect(control).toHaveCount(0);
      if(status!==401) await expect(panel.getByRole("button",{name:"重新读取"})).toBeVisible();
      expect(writes).toEqual([]); expect(errors).toEqual([]);
    });
  }
}

test("日志分类保留自由输入、常用候选和级别；更换登录不触发网盘请求", async ({ page }, testInfo) => {
  const signals = await fixture(page);
  await page.goto("/system/logs");
  const category = page.getByRole("combobox", { name: "日志分类" });
  await expect(category).toBeVisible();
  const settings = await category.evaluate(node => {
    const input = node as HTMLInputElement;
    return { hasIcon: !!input.closest(".filter-search")?.querySelector("svg"), options: [...(input.list?.options ?? [])].map(o => o.value) };
  });
  expect(settings).toEqual({hasIcon: true, options: ["main", "pansou", "pipeline", "telegram"]});
  await expect(page.getByText("警告及以上",{exact: true})).toHaveCount(1);
  const filter = page.waitForRequest(req => {
    const url = new URL(req.url()); return url.pathname === "/api/v1/logs" && url.searchParams.get("category") === "custom.component"
      && url.searchParams.get("level") === "problems";
  });
  await category.fill("custom.component");
  await filter;
  await testInfo.attach("日志筛选", {body: await page.locator(".filter-bar").screenshot({path:testInfo.outputPath("log-filter.png")}), contentType: "image/png"});
  await page.goto("/system/config/115");
  const card = page.locator(".drive-row").first();
  const button = card.getByText("更换登录", {exact: true});
  await expect(button).toHaveAttribute("data-variant","outline");
  expect(await button.evaluate(el => getComputedStyle(el,"::after").content)).toBe("none");
  await button.focus(); await page.keyboard.press("Enter");
  await expect(card.getByRole("button",{name:"重新扫码"})).toBeVisible();
  await testInfo.attach("115 操作区", {body: await card.screenshot({path:testInfo.outputPath("login.png")}), contentType: "image/png"});
  await button.press("Space"); await expect(card.getByRole("button",{name:"重新扫码"})).toBeHidden();
  await card.getByText("连接详情", {exact: true}).click(); await expect(card.getByText(/登录端 web/)).toBeVisible();
  expect(signals).toEqual({ errors: [], writes: [] });
});

test("缺集卡片内部两项展开使用相同分隔线、边距与操作高度", async ({ page }, testInfo) => {
  const signals = await fixture(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({json:{
    counts:{all:1,review:1,processing:0,waiting:0,unavailable:0}, items:[{
      subscriptionId:"sub-1",title:"将夜",season:1,episode:2,taskId:"one",group:"review",reason:"等待确认",canSearch:false,
      searches:[{source:"pansou",status:"已检索",hits:2,checkedAt:"2026-12-28T10:00:00Z"}],
    }], total:1, searchable:0, inventoryBlocked:0, outcomes:[],
  }}));
  await page.route("**/api/v1/jobs/media%3Aone/transfer-facts", route => route.fulfill({json:{
    scope:"request", submission:"unknown", cloud:"unknown",fileIdentity:"unknown",inventory:"missing",
  }}));
  await page.goto("/subscriptions/gaps");
  const card = page.locator(".gap-row").first(), disclosures = card.locator(":scope > details");
  await expect(disclosures).toHaveCount(2);
  const metrics = await disclosures.evaluateAll(nodes => nodes.map(n => {
    const css = getComputedStyle(n), summary = n.querySelector("summary")!;
    return [css.borderTopWidth,css.borderLeftWidth,css.borderBottomWidth,css.borderRadius,css.padding,css.backgroundColor,
      summary.getBoundingClientRect().height,getComputedStyle(summary).paddingInline];
  }));
  expect(metrics[0]).toEqual(metrics[1]); expect(metrics[0].slice(0,5)).toEqual(["1px","0px","0px","0px","0px"]);
  await card.getByText("查看本集状态",{exact:true}).click();
  await expect(card.getByText("NAS 库存",{exact:true})).toBeVisible();
  await card.getByText("检索记录 · 1",{exact:true}).click(); await expect(card.getByText(/本次查询返回 2 条/)).toBeVisible();
  await expect(card.getByRole("link",{name:/将夜/})).toHaveAttribute("href", /subscriptions\/sub-1/);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await testInfo.attach("缺集卡片", {body: await card.screenshot({path:testInfo.outputPath("gap.png")}), contentType:"image/png"});
  expect(signals).toEqual({errors:[],writes:[]});
});
