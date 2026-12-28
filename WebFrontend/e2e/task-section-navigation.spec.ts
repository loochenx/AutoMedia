import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

const flags = { decisionDeepLinks: true, decisionInbox: true, functions: {}, modules: {}, queue: {} };
const row = (n: number) => ({
  id: "media:sample-" + n, ownerId: "sample-" + n, kind: "media", subscriptionId: "sample",
  itemId: null, season: 1, episode: n, title: "示例剧集 · S01E" + n, reason: "source_choice",
  updatedAt: "revision-" + n, cursor: "after-" + n,
});
const current = row(69);
const detail = { ...current, kind: "media_pipeline", domainTaskId: current.ownerId, module: "media",
  state: "waiting_user", pipelineState: "awaiting_selection", events: [], children: [], relatedTasks: [] };

async function fixtures(page: Page) {
  await installMobileFixtures(page);
  const reads: URL[] = [], writes: string[] = [];
  page.on("request", req => {
    const url = new URL(req.url());
    if (url.pathname.startsWith("/api/")) {
      reads.push(url);
      if (req.method() !== "GET" || url.searchParams.get("verify") === "true") writes.push(req.method() + " " + url.pathname);
    }
  });
  await page.route("**/api/v1/jobs/summary", r => r.fulfill({ json: flags }));
  await page.route("**/api/v1/reviews/inbox?*", r => {
    const p = new URL(r.request().url()).searchParams;
    const items = p.get("decisionId") === current.id || p.has("cursor") ? [current] : [row(68)];
    return r.fulfill({ json: { items, total: 2, asOf: "now", nextCursor: !p.has("cursor") && !p.has("decisionId") ? "after-68" : null } });
  });
  await page.route("**/api/v1/jobs?*", r => r.fulfill({json:{items:[detail],nextCursor:null}}));
  await page.route(/\/api\/v1\/jobs\/media(?::|%3A)sample-69$/i, r=>r.fulfill({json:detail}));
  await page.route("**/api/v1/tasks/sample-69/candidates", r => r.fulfill({json:[{
    id:"local-choice", title:"隔离候选", transferType:"magnet", linkCheckApplicable:false,
  }]}));
  return {reads, writes};
}

test("能力未知不展示旧筛选，不读人工作业；503 可重试，确认后只有一个待办入口", async ({page}) => {
  const {reads,writes} = await fixtures(page);
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  let unavailable = true;
  await page.route("**/api/v1/jobs/summary", async r => {
    await gate;
    return unavailable ? r.fulfill({status:503,json:{}}) : r.fulfill({json:flags});
  });
  await page.goto("/jobs?state=attention");
  try {
    await expect(page.getByText("正在加载任务中心…")).toBeVisible();
    await expect(page.getByLabel("按处理原因筛选")).toHaveCount(0);
    await expect(page.getByRole("button",{name:/待我处理/})).toHaveCount(0);
    expect(reads.some(u=>u.pathname === "/api/v1/jobs" || u.pathname.endsWith("/reviews/inbox"))).toBe(false);
  } finally { release(); }
  const retry = page.getByRole("button",{name:"重新读取",exact:true});
  await expect(retry).toBeVisible();
  await expect(page.getByLabel("按处理原因筛选")).toHaveCount(0);
  unavailable=false;
  await retry.click();
  await expect(page).toHaveURL(/\/jobs\/inbox$/);
  await expect(page.getByRole("link",{name:"待我处理",exact:true})).toHaveCount(1);
  await expect(page.getByRole("heading",{name:"待我处理",exact:true})).toBeVisible();
  await expect(page.getByRole("button",{name:/待我处理/})).toHaveCount(0);
  await expect(page.locator("a[data-decision-id]")).toHaveCount(1);
  expect(writes).toEqual([]);
});

test("E69：旧书签 → 第二页选源 → 打开/取消确认 → 刷新 → 原行；无转存", async ({page}) => {
  const {reads,writes}=await fixtures(page);
  await page.goto("/jobs?view=reviews&after=after-68");
  await expect(page).toHaveURL(u=>u.pathname==="/jobs/inbox" && u.searchParams.get("scope")==="resources" && u.searchParams.get("after")==="after-68");
  const action = page.locator('a[data-decision-id="media:sample-69"]');
  await action.click();
  await expect(page.getByRole("heading",{name:/选择资源.*E69/})).toBeVisible();
  await page.getByRole("button",{name:"选择资源",exact:true}).click();
  const confirm=page.getByRole("dialog",{name:"确认获取所选资源"});
  await expect(confirm).toBeVisible();await confirm.getByRole("button",{name:"取消"}).click();
  await expect(confirm).toHaveCount(0);
  await page.reload();
  await page.getByRole("link",{name:"返回待办",exact:true}).click();
  await expect(action).toBeFocused();
  await expect(page).toHaveURL(u=>u.pathname==="/jobs/inbox" && u.searchParams.get("after")==="after-68" && u.searchParams.get("scope")==="resources");
  await expect(page.getByRole("link",{name:"回到待办首页"})).toBeVisible();
  expect(reads.filter(u=>u.pathname.endsWith("/reviews/inbox") && !u.searchParams.has("decisionId")).every(u=>u.searchParams.get("scope")==="resources")).toBe(true);
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  expect(writes).toEqual([]);
});

test("浏览器前进后退只切换对应分区，重载保留双筛选；旧 task 和 job 都保留来源", async ({page})=>{
  const {reads,writes}=await fixtures(page);
  await page.goto("/jobs?state=done&history=failed&function=transfer");
  const history = (u: URL)=>u.pathname==="/jobs/queue" && u.searchParams.get("history")==="failed" && u.searchParams.get("function")==="transfer";
  await expect(page).toHaveURL(history);
  await expect(page.getByRole("button",{name:"失败记录",pressed:true})).toBeVisible();
  await page.getByRole("link",{name:"待我处理",exact:true}).click();
  await expect(page.locator("a[data-decision-id]")).toHaveCount(1);
  await page.goBack();await expect(page).toHaveURL(history);
  await page.goForward();await expect(page).toHaveURL(/\/jobs\/inbox$/);
  await page.goBack();await page.reload();await expect(page).toHaveURL(history);
  await expect(page.getByRole("button",{name:"失败记录",pressed:true})).toBeVisible();
  for (const key of ["task","job"]) {
    await page.goto("/jobs?state=done&history=failed&function=transfer&"+key+"=media%3Asample-69");
    await expect(page.getByRole("heading",{name:detail.title})).toBeVisible();
    await page.getByRole("link",{name:"返回任务中心",exact:true}).click();
    await expect(page).toHaveURL(history);
  }
  expect(reads.some(u=>u.pathname==="/api/v1/jobs" && u.searchParams.get("states")==="failed" && u.searchParams.get("function")==="transfer")).toBe(true);
  expect(writes).toEqual([]);
});

test("旧原因过滤保留查询，去掉过滤后直接进入待办；明确的旧后端仍提供原操作", async ({page})=>{
  const {reads,writes}=await fixtures(page);
  await page.goto("/jobs?state=attention&function=transfer&attention=original_file");
  await expect(page).toHaveURL(u=>u.pathname==="/jobs/inbox" && u.searchParams.get("attention")==="original_file");
  await expect(page.getByRole("button",{name:/清除筛选.*查看所有待办/})).toBeVisible();
  expect(reads.some(u=>u.pathname==="/api/v1/jobs" && u.searchParams.get("disposition")==="human" && u.searchParams.get("function")==="transfer" && u.searchParams.get("attention")==="original_file")).toBe(true);
  await page.getByRole("button",{name:/清除筛选.*查看所有待办/}).click();
  await expect(page.locator("a[data-decision-id]")).toHaveCount(1);
  await page.route("**/api/v1/jobs/summary",r=>r.fulfill({json:{...flags,decisionInbox:false,decisionDeepLinks:false}}));
  await page.goto("/jobs?state=attention");
  await expect(page.getByLabel("按处理原因筛选")).toBeVisible();
  await expect(page).toHaveURL(/\/jobs\?state=attention$/);
  expect(writes).toEqual([]);
});

test("任务主入口不随上次队列漂移；每个执行态仍能直达且不后台读取人工待办", async ({page})=>{
  const {reads,writes} = await fixtures(page);
  await page.addInitScript(()=>localStorage.setItem("automedia.jobs.state","done"));
  await page.goto("/jobs");
  await expect(page).toHaveURL(/\/jobs\/inbox$/);
  await expect(page.getByRole("heading",{name:"待我处理",exact:true})).toBeVisible();
  for (const [bucket,states,disposition] of [
    ["running","running,queued",null], ["waiting","waiting_resource,waiting_retry",null],
    ["watch","waiting_user,failed","watch"], ["done","succeeded,cancelled,failed","history"],
  ] as const) {
    reads.length=0;
    await page.goto("/jobs?state="+bucket+"&function=transfer");
    await expect(page).toHaveURL(u=>u.pathname==="/jobs/queue" && u.searchParams.get("state")===bucket);
    await expect(page.getByRole("button",{name:/示例剧集/})).toBeVisible();
    expect(reads.some(u=>u.pathname==="/api/v1/jobs" && u.searchParams.get("states")===states
      && u.searchParams.get("disposition")===disposition && u.searchParams.get("function")==="transfer")).toBe(true);
    expect(reads.some(u=>u.pathname==="/api/v1/reviews/inbox")).toBe(false);
    await expect(page.getByRole("button",{name:/待我处理/})).toHaveCount(0);
  }
  await page.goto("/jobs?follow=1");
  await expect(page.getByRole("heading",{name:"我触发的任务"})).toBeVisible();
  await page.goto("/jobs?view=logs&level=info#old");
  await expect(page).toHaveURL(u=>u.pathname==="/system/logs" && u.searchParams.get("level")==="info" && u.hash==="#old");
  expect(writes).toEqual([]);
});
