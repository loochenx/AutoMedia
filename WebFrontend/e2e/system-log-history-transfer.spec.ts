
import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

function entry(message: string, timestamp: string, category = "fixture.scope") {
  return { eventId: `fixture:${timestamp}:${message}`, timestamp, level: "ERROR", category, message };
}
const current = entry("首页最新的日志", "2026-12-19T12:00:00Z");
const boundary = entry("跨页重合的一条日志", "2026-12-19T11:00:00Z");
const older = entry("较早的日志", "2026-12-19T10:00:00Z");
const distinctTie = { ...boundary, eventId: "separate-event-at-same-time-with-same-text" };
const more = (page: Page) => page.getByRole("button", {name: "加载更早日志", exact: true});
const windowUrl = "/system/logs?level=ERROR&category=fixture.scope&since=2026-12-19T08%3A00%3A00Z&until=2026-12-19T13%3A00%3A00Z";

test("加载更早日志保留时间、级别及分类；失败可重试、跨页去重、重复游标停止", async ({ page }) => {
  await installMobileFixtures(page);
  let olderReads = 0;
  await page.route("**/api/v1/logs?*", route => {
    expect(route.request().method()).toBe("GET");
    const scope = new URL(route.request().url()).searchParams;
    expect(Object.fromEntries(scope)).toMatchObject({level:"ERROR", category:"fixture.scope",
      since:"2026-12-19T08:00:00Z",until:"2026-12-19T13:00:00Z",limit:"200"});
    const cursor = scope.get("cursor");
    if (!cursor) return route.fulfill({ json: { items: [current,boundary], nextCursor: boundary.timestamp } });
    expect(cursor).toBe(boundary.timestamp);
    return ++olderReads === 1 ? route.fulfill({status: 503, json:{detail:"模拟暂时读取失败"}})
      : route.fulfill({json:{items:[boundary, distinctTie, older], nextCursor: boundary.timestamp}});
  });
  await page.goto(windowUrl);
  await expect(page.getByText(current.message)).toBeVisible();
  await more(page).click();
  await expect(page.getByText("暂时无法加载更早日志，已保留当前记录。")).toBeVisible();
  await expect(page.getByText(current.message)).toBeVisible();
  expect(olderReads).toBe(1);
  await page.getByRole("button", {name:"重试加载更早日志"}).click();
  await expect(page.getByText(older.message)).toBeVisible();
  await expect(page.getByText(boundary.message)).toHaveCount(2);
  await expect(more(page)).toHaveCount(0);
  expect(olderReads).toBe(2);
  expect(new URL(page.url()).searchParams.has("cursor")).toBe(false);
});

test("刷新最新时已加载的较早日志不丢；变更分类立即停用原上下文并从新首页开始", async ({ page }) => {
  await installMobileFixtures(page);
  await page.clock.install();
  const refreshed = entry("轮询看到的新日志", "2026-12-19T12:20:00Z");
  const filtered = entry("另一个分类的日志", "2026-12-19T12:30:00Z", "another");
  let update = false;
  const requests: Array<{category: string | null; cursor: string | null}> = [];
  await page.route("**/api/v1/logs?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const category = params.get("category"), cursor = params.get("cursor");
    requests.push({category,cursor});
    if (category === "another") return route.fulfill({json:{items:[filtered],nextCursor:null}});
    return route.fulfill({json:cursor?{items:[older],nextCursor:null}
      :{items:update?[refreshed,current,boundary]:[current,boundary],nextCursor:boundary.timestamp}});
  });
  await page.goto(windowUrl); await more(page).click();await expect(page.getByText(older.message)).toBeVisible();
  update = true;
  await page.clock.runFor(10_200);
  await expect(page.getByText(refreshed.message)).toBeVisible();
  await expect(page.getByText(older.message)).toBeVisible();
  await page.getByRole("combobox",{name:"日志分类"}).fill("another");
  await page.clock.runFor(600);
  await expect(page.getByText(filtered.message)).toBeVisible();
  await expect(page.getByText(older.message)).toHaveCount(0);
  expect(requests.some(x=>x.category==="another" && !x.cursor)).toBe(true);
  expect(requests.some(x=>x.category==="another" && x.cursor)).toBe(false);
  await page.getByRole("combobox",{name:"日志分类"}).fill("fixture.scope");
  await page.clock.runFor(600);
  await expect(more(page)).toBeVisible();await expect(page.getByText(older.message)).toHaveCount(0);
});

test("分页过期保留当前日志，按同一筛选重新读取而不重发失效游标", async ({ page }) => {
  await installMobileFixtures(page);
  let expired = 0, initial = 0;
  await page.route("**/api/v1/logs?*",route=>{
    const params = new URL(route.request().url()).searchParams;
    expect(params.get("level")).toBe("ERROR");
    expect(params.get("category")).toBe("fixture.scope");
    expect(params.get("until")).toBe("2026-12-19T13:00:00Z");
    if (params.has("cursor")) {
      expired++;
      return route.fulfill({status:409,json:{detail:"日志分页已失效，请重新读取。"}});
    }
    return route.fulfill({json:++initial===1?{items:[current],nextCursor:"stale"}
      :{items:[older],nextCursor:null}});
  });
  await page.goto(windowUrl);
  await more(page).click();
  await expect(page.getByText(current.message)).toBeVisible();
  await expect(page.getByText("较早的分页已失效，已保留当前记录。")).toBeVisible();
  await expect(page.getByRole("button",{name:"重试加载更早日志"})).toHaveCount(0);
  await page.getByRole("button",{name:"重新读取日志"}).click();
  await expect(page.getByText(older.message)).toBeVisible();
  expect([initial,expired]).toEqual([2,1]);
});

const example = "https://115.com/s/samplefixture";
const title = "家庭 115 · 转存/离线测试";
async function openTransfer(page: Page) {
  await page.goto("/system/config/115");
  await page.getByRole("button",{name:"更多操作：家庭 115"}).click();
  await page.getByRole("menuitem",{name:"转存/离线测试"}).click();
  const dialog = page.getByRole("dialog",{name:title});
  await dialog.getByLabel("分享 / ed2k / magnet 链接").fill(example);
  await dialog.getByLabel("目标目录 ID").fill("123");
  return dialog;
}
const discard = (page: Page) => page.getByRole("dialog",{name:"放弃尚未保存的修改？"});
const receipt = "115 转存任务已提交";
async function mockTransfer(page: Page, options: { failInitially?: boolean } = {}) {
  await installMobileFixtures(page);
  const calls: unknown[] = [];
  let release: (()=>void) | undefined;
  await page.route("**/api/v1/drives/drive-1/transfer-test", async route => {
    expect(route.request().method()).toBe("POST");
    calls.push(route.request().postDataJSON());
    if(options.failInitially && calls.length===1) return route.fulfill({json:{ok:false,providerMessage:"模拟未接受"}});
    await new Promise<void>(resolve => { release=resolve; });
    return route.fulfill({json:{ok:true,transferType:"share",transferState:"processing"}});
  });
  return {calls, finish:()=>release?.()};
}

for (const close of ["关闭","Escape"] as const) test(`115 接受后按 ${close} 可退出且页内仍能查看结果，不重提同一请求`, async ({page}) =>{
  const {calls,finish} = await mockTransfer(page);
  const dialog = await openTransfer(page);
  const submit = dialog.getByRole("button",{name:"提交测试"});
  await submit.click();
  await expect.poll(()=>calls.length).toBe(1);
  await expect(submit).toBeDisabled();
  await expect(dialog.getByRole("status").filter({hasText:"正在提交测试"})).toBeVisible();
  await page.keyboard.press("Escape");
  const pendingClose = page.getByRole("dialog",{name:"关闭测试窗口？"});
  await expect(pendingClose).toContainText("关闭窗口不会取消已提交的测试");
  await expect(discard(page)).toHaveCount(0);
  await pendingClose.getByRole("button",{name:"返回测试"}).click();
  await expect(dialog).toBeVisible();
  expect(calls).toHaveLength(1);
  finish();
  const shown = dialog.getByRole("status").filter({hasText:receipt});
  await expect(shown).toContainText("上次测试");
  await expect(shown).toContainText("本标签页记录");
  const accepted = await shown.innerText();
  await expect(submit).toBeDisabled();
  const closed = close === "Escape" ? page.keyboard.press("Escape") : dialog.getByRole("button",{name:"关闭", exact:true}).click();
  await closed;
  await expect(dialog).toHaveCount(0); await expect(discard(page)).toHaveCount(0);
  const currentReceipt = page.getByRole("status").filter({hasText:receipt});
  await expect(currentReceipt).toHaveText(accepted);
  await page.reload();
  await expect(currentReceipt).toHaveText(accepted);
  await page.getByRole("button",{name:"更多操作：家庭 115"}).click();
  await page.getByRole("menuitem",{name:"转存/离线测试"}).click();
  await expect(dialog.getByRole("status").filter({hasText:receipt})).toHaveText(accepted);
  await expect(dialog.getByLabel("分享 / ed2k / magnet 链接")).toBeEmpty();
  await expect(dialog.getByLabel("目标目录 ID")).toBeEmpty();
  const stored = await page.evaluate(() => JSON.parse(sessionStorage.getItem("automedia.115-test-receipt.v1") ?? "null"));
  expect(stored).toEqual({kind:"share",acceptedAt:expect.any(Number)});
  expect(calls).toEqual([{shareUrl:example,targetCid:"123",confirm:true}]);
});

test("115 等待响应时关闭窗口不取消请求且不可重复发起", async ({page}) => {
  const {calls,finish} = await mockTransfer(page);
  const dialog = await openTransfer(page);
  await dialog.getByRole("button",{name:"提交测试"}).click();
  await expect.poll(()=>calls.length).toBe(1);
  await expect(dialog.getByRole("status").filter({hasText:"正在提交测试"})).toBeVisible();
  await page.keyboard.press("Escape");
  const pendingClose = page.getByRole("dialog",{name:"关闭测试窗口？"});
  await pendingClose.getByRole("button",{name:"关闭窗口",exact:true}).click();
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("status").filter({hasText:"正在提交测试"})).toBeVisible();
  await page.getByRole("button",{name:"更多操作：家庭 115"}).click();
  await expect(page.getByRole("menuitem",{name:"转存/离线测试"})).toBeDisabled();
  expect(calls).toHaveLength(1);
  finish();
  await expect(page.getByRole("status").filter({hasText:receipt})).toBeVisible();
  expect(calls).toHaveLength(1);
});

test("115 拒绝后内容仍受保护；手动重试接受后，在请求期间改的内容仍是独立草稿",async({page})=>{
  const {calls,finish}=await mockTransfer(page,{failInitially:true});
  const dialog=await openTransfer(page), submit=dialog.getByRole("button",{name:"提交测试"});
  const target=dialog.getByLabel("目标目录 ID");
  await submit.click();await expect(dialog.getByText("模拟未接受")).toBeVisible();
  await page.keyboard.press("Escape");await expect(discard(page)).toBeVisible();
  await discard(page).getByRole("button",{name:"继续编辑"}).click();await expect(target).toHaveValue("123");
  await submit.click();await expect.poll(()=>calls.length).toBe(2);
  await target.fill("456");
  finish();
  await expect(dialog.getByRole("status")).toContainText(receipt);await expect(target).toHaveValue("456");
  await page.keyboard.press("Escape");await expect(discard(page)).toBeVisible();
  await discard(page).getByRole("button",{name:"放弃修改并关闭"}).click();
  await expect(dialog).toHaveCount(0);await expect(page.getByRole("status").filter({hasText:receipt})).toBeVisible();
  expect(calls).toEqual([{shareUrl:example,targetCid:"123",confirm:true},{shareUrl:example,targetCid:"123",confirm:true}]);
});

test("系统退出与候选规则按内容宽度，手机仍保留 44px 点击区", async ({page})=>{
  await installMobileFixtures(page);
  const width = page.viewportSize()?.width ?? 1440;
  if(width<768) {
    await page.goto("/system/status");
    const target=page.locator("main").getByRole("button",{name:"退出登录"});
    const box=await target.boundingBox();
    expect(box!.width).toBeLessThan(200);
    expect(box!.height).toBeGreaterThanOrEqual(44);
  }
  await page.goto("/system/config/resources");
  for(const name of ["画质优先","文件大小优先"]){
    const target=page.getByRole("button",{name,exact:true});
    await expect(target).toBeVisible();
    const box=await target.boundingBox();
    expect(box!.width).toBeLessThan(200);
    expect(box!.height).toBeGreaterThanOrEqual(44);
  }
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
});
