import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

test("跟进任务在导航提示，不占正文；重试确认与解除跟进分开", async ({ page }, testInfo) => {
  if (testInfo.project.name === "mobile") await page.setViewportSize({width:320,height:640});
  await installMobileFixtures(page);
  const mutations: string[] = [];
  page.on("request", req => {
    if (new URL(req.url()).pathname.startsWith("/api/v1/") && req.method() !== "GET") mutations.push(req.method());
  });
  await page.route("**/api/v1/jobs/track?*", route => route.fulfill({json:{items:[{
    id:"job:mobile-1", title:"跟进失败示例", kind:"demo", state:"failed", canRetry:true, canResubmit:true,
    error:{message:"raw-private-error fixture"},
  }], missingIds:[]}}));
  await page.route("**/api/v1/notifications", route => route.fulfill({
    json: { decisionInbox: true, unread: 0, items: [], conditions: [] },
  }));
  await page.route("**/api/v1/reviews/inbox?*", route => route.fulfill({
    json: { items: [], total: 3 },
  }));
  await page.goto("/config?tab=paths");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading",{name:"配置中心"})).toBeVisible();
  const nav = page.getByRole("navigation", {name:page.viewportSize()!.width<768 ? "底部导航":"主导航"});
  const tasks = nav.getByRole("link",{name:"任务",exact:true});
  await expect(tasks.locator(".task-follow-count")).toHaveText("1");
  await expect(tasks).toHaveAttribute("href","/jobs");
  await expect(tasks.locator(".nav-icon svg")).toBeVisible();
  await expect(tasks).toHaveAccessibleDescription("本浏览器跟进 1 项任务，其中 1 项待处理");
  await page.getByRole("button", {name:"通知", exact:true}).click();
  const notifications = page.getByRole("dialog", {name:"通知"});
  await expect(notifications.getByRole("button", {name:"待我处理 · 全部 3 项"})).toBeVisible();
  await notifications.getByRole("button", {name:"关闭"}).click();
  await expect(notifications).toHaveCount(0);
  await expect(page.locator(".job-float")).toHaveCount(0);
  await expect(main.getByText("跟进失败示例")).toHaveCount(0);
  await tasks.click();
  await expect(main.getByRole("heading",{name:"任务中心"})).toBeVisible();
  await main.getByRole("link",{name:"查看跟进任务"}).click();
  const tracked = main.getByRole("region",{name:"我触发的任务"});
  await expect(tracked.getByText("跟进失败示例")).toBeVisible();
  await expect(main.getByText(/raw-private-error/)).toHaveCount(0);
  const retry = main.getByRole("button",{name:"重新提交转存"});
  await retry.click();
  const guard = page.getByRole("dialog",{name:"重新提交转存"});
  await expect(guard.getByText(/确认无任务和文件后提交一次/)).toBeVisible();
  await guard.getByRole("button",{name:"取消"}).click();
  await expect(retry).toBeFocused();
  await tracked.getByRole("button",{name:"不再跟进：跟进失败示例"}).click();
  await expect(tasks.locator(".task-follow-count")).toHaveCount(0);
  await expect(tasks).not.toHaveAttribute("aria-describedby");
  await expect(main.getByText("暂无跟进任务")).toBeVisible();
  await main.getByRole("link",{name:"查看全部任务"}).click();
  await expect(main.getByRole("link",{name:"查看跟进任务"})).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(mutations).toEqual([]);
});

test("跟进只请求最近 24 小时的最后 20 个任务，列表不在其他页面展开", async ({ page }) => {
  const key = "automedia.activeJobs.v1";
  const ids = Array.from({length: 25}, (_, index) => `job:bound-${index + 1}`);
  const visibleIds = ids.slice(-20);
  await page.addInitScript(({ key, ids }) => {
    const now = Date.now();
    localStorage.setItem(key, JSON.stringify([
      ...ids.map(id => ({id, addedAt: now - 1000})),
      {id: "job:expired", addedAt: now - 25 * 60 * 60 * 1000},
    ]));
  }, {key, ids});
  let requests = 0;
  const writes: string[] = [];
  await page.route("**/api/v1/**", route => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() !== "GET") writes.push(req.method());
    if (url.pathname.endsWith("/auth/session")) return route.fulfill({json: {authenticated: true, csrfToken: "fixture"}});
    if (url.pathname.endsWith("/jobs/track")) {
      requests++;
      const live = url.searchParams.getAll("ids");
      expect(live).toEqual(visibleIds);
      return route.fulfill({json: {items: live.map(id => ({id, title:`跟进 ${id}`, kind:"demo", state:"queued"})), missingIds:[]}});
    }
    if (url.pathname.endsWith("/jobs")) return route.fulfill({json: {items:[], nextCursor:null}});
    return route.fulfill({json:{}});
  });
  await page.goto("/manage");
  const nav = page.getByRole("navigation", {name:page.viewportSize()!.width < 768 ? "底部导航" : "主导航"});
  const tasks = nav.getByRole("link", {name:"任务", exact:true});
  await expect(tasks.locator(".task-follow-count")).toHaveText("9+");
  await expect(tasks).toHaveAccessibleDescription(/本浏览器跟进 20 项任务/);
  await expect(tasks).toHaveAttribute("href", "/jobs");
  await expect(page.locator(".mini-job, .job-float")).toHaveCount(0);
  expect(await page.evaluate(key => JSON.parse(localStorage.getItem(key) || "[]")
    .map((item: {id: string}) => item.id), key)).toEqual(visibleIds);
  await tasks.click();
  await page.getByRole("link", {name:"查看跟进任务"}).click();
  const list = page.getByRole("region", {name:"我触发的任务"});
  await expect(list.getByRole("article")).toHaveCount(20);
  await expect(list.getByText("跟进 job:bound-6", {exact:true})).toBeVisible();
  await expect(list.getByText("跟进 job:expired", {exact:true})).toHaveCount(0);
  expect(requests).toBeGreaterThan(0);
  expect(writes).toEqual([]);
});

test("多条跟进任务只重试点击的那一条", async ({ page }) => {
  const jobs = ["甲", "乙"].map((title, index) => ({
    id: `job:failed-${index}`, title, state: "failed", kind: "demo", canRetry: true,
  }));
  await page.addInitScript(items => {
    localStorage.setItem("automedia.activeJobs.v1", JSON.stringify(items.map(({id}) => ({id, addedAt: Date.now()}))));
  }, jobs);
  const writes: string[] = [];
  await page.route("**/api/v1/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== "GET") writes.push(path);
    if (path.endsWith("/auth/session")) return route.fulfill({json: {authenticated: true, csrfToken: "fixture"}});
    if (path.endsWith("/jobs/track")) return route.fulfill({json: {items: jobs, missingIds: []}});
    return route.fulfill({json: {}});
  });
  await page.goto("/jobs?follow=1");
  const second = page.getByRole("article").filter({hasText: "乙"});
  await second.getByRole("button", {name: "重试：乙"}).click();
  await expect(page.getByText("已重试", {exact: true})).toBeVisible();
  expect(writes).toEqual(["/api/v1/jobs/job%3Afailed-1/retry"]);
});

test("跟进任务首次读取失败时保留入口，恢复后显示进度", async ({ page }) => {
  await installMobileFixtures(page);
  let offline = true;
  await page.route("**/api/v1/jobs/track?*", route => offline
    ? route.fulfill({status: 503, json: {}})
    : route.fulfill({json: {items: [{id: "job:mobile-1", title: "已恢复跟进", state: "running", kind: "demo"}], missingIds: []}}));
  await page.goto("/jobs");
  await expect(page.locator("#job-follow-status")).toContainText("进度读取失败");
  await page.getByRole("link", {name: "查看跟进任务"}).click();
  await expect(page.getByText(/跟进任务读取失败/)).toBeVisible();
  await expect(page.getByText("暂无跟进任务")).toHaveCount(0);
  offline = false;
  await page.evaluate(() => window.dispatchEvent(new Event("online")));
  await expect(page.getByText("已恢复跟进")).toBeVisible();
  await expect(page.getByText(/跟进任务读取失败/)).toHaveCount(0);
});
