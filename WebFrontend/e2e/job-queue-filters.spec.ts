import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function jobsFixture(page: Page) {
  await installMobileFixtures(page);
  const reads: string[] = [];
  const writes: string[] = [];
  page.on("request", r => {if (r.url().includes("/api/v1/") && r.method() !== "GET") writes.push(r.method());});
  const jobs = ["system", "search"].flatMap(fn => ["succeeded", "failed"].map(state => ({
    id: `job:${fn}-${state}`, title: `${fn} ${state}`, function: fn, state,
  })));
  await page.route("**/api/v1/jobs/summary", route => route.fulfill({json:{
    modules:{}, functions:{system:{succeeded:1,failed:1},search:{succeeded:1,failed:1}},
    historyFunctions:{system:2,search:2},
  }}));
  await page.route("**/api/v1/jobs?*", route => {
    const q = new URL(route.request().url()).searchParams;
    reads.push(q.toString());
    const states = q.get("states")?.split(",") || [];
    return route.fulfill({json:{items:jobs.filter(j => states.includes(j.state) &&
      (!q.get("function") || j.function === q.get("function"))), nextCursor:null}});
  });
  return {reads, writes};
}

test("范围与功能组合筛选，重复点选不重置，刷新与前进后退保留组合", async ({page}) => {
  const {reads, writes} = await jobsFixture(page);
  await page.goto("/jobs/queue?state=done");
  const button = (name: string | RegExp) => page.getByRole("button", {name, exact:typeof name === "string"});
  const failed = button("失败记录");
  const all = button("全部记录");
  const system = button(/^系统作业/);
  const cards = page.locator(".job-list article");
  await expect(failed).toHaveAttribute("aria-pressed","true");
  await expect(cards).toHaveCount(2);
  await all.click();
  await expect(all).toHaveAttribute("aria-pressed","true");
  await expect(cards).toHaveCount(4);
  const url = new URL(page.url());
  expect(url.pathname).toBe("/jobs/queue");
  expect(Object.fromEntries(url.searchParams)).toEqual({state:"done", history:"all"});
  await system.click();
  await expect(cards).toHaveCount(2);
  await expect(cards).toHaveText([/system/, /system/]);
  const combined = page.url();
  await all.click(); await button(/^处理记录/).click(); await system.click();
  await expect(page).toHaveURL(combined);
  await expect(system).toHaveAttribute("aria-pressed","true");
  await failed.click();
  await expect(cards).toHaveCount(1); await expect(cards).toHaveText([/system failed/]);
  await expect(system).toHaveAttribute("aria-pressed","true");
  await expect(failed).toHaveAttribute("aria-pressed","true");
  const scopedFailure = page.url();
  await failed.click(); await page.reload();
  await expect(cards).toHaveText([/system failed/]);
  await button(/^检索/).click();
  await expect(cards).toHaveText([/search failed/]);
  await expect(failed).toHaveAttribute("aria-pressed","true");
  await page.goBack(); await expect(page).toHaveURL(scopedFailure);
  await expect(cards).toHaveText([/system failed/]);
  await page.goBack(); await expect(page).toHaveURL(combined);
  await expect(all).toHaveAttribute("aria-pressed","true");
  await page.goForward(); await expect(page).toHaveURL(scopedFailure);
  await expect(cards).toHaveText([/system failed/]);
  await button("全部").click();
  await expect(cards).toHaveText([/system failed/, /search failed/]);
  expect(reads.some(q => {const p = new URLSearchParams(q);return p.get("function") === "system" && p.get("states") === "failed" && p.get("disposition") === "history";})).toBe(true);
  expect(writes).toEqual([]);
});

test("旧功能书签仍显示全部记录，切换失败范围保留功能", async ({page}) => {
  const {writes} = await jobsFixture(page);
  await page.goto("/jobs/queue?state=done&function=system");
  const oldUrl = page.url();
  const all = page.getByRole("button",{name:"全部记录",exact:true});
  await expect(all).toHaveAttribute("aria-pressed","true");
  await all.click(); await expect(page).toHaveURL(oldUrl);
  await expect(page.locator(".job-list article")).toHaveText([/system succeeded/, /system failed/]);
  await page.getByRole("button",{name:"失败记录",exact:true}).click();
  await expect(page.locator(".job-list article")).toHaveText([/system failed/]);
  await page.goBack(); await expect(page).toHaveURL(oldUrl);
  expect(writes).toEqual([]);
});
