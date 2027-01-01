import { expect, test, type Page } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

function media() {
  return { id: "media:one", ownerId: "one", kind: "media", subscriptionId: "sub-a", season: 1, episode: 3,
    title: "将夜 · S01E03", reason: "source_choice", cursor: "c1", updatedAt: "r1" };
}

async function inbox(page: Page, rows: { id: string; cursor: string }[]) {
  await installMobileFixtures(page);
  const queries: URLSearchParams[] = [];
  const flags = { decisionDeepLinks: true, decisionInbox: true };
  await page.route("**/api/v1/jobs/summary", r => r.fulfill({ json: { ...flags, functions: {}, modules: {}, queue: {} } }));
  await page.route("**/api/v1/notifications", r => r.fulfill({ json: { ...flags, unread: 0, items: [], conditions: [] } }));
  await page.route("**/api/v1/reviews/inbox?*", r => {
    const p = new URL(r.request().url()).searchParams;
    queries.push(p);
    const items = p.has("decisionId") ? rows.filter(row => row.id === p.get("decisionId"))
      : rows.slice(rows.findIndex(row => row.cursor === p.get("cursor")) + 1);
    return r.fulfill({ json: { items, total: rows.length, nextCursor: null, asOf: "now" } });
  });
  return queries;
}

async function candidates(page: Page, row: ReturnType<typeof media>) {
  await page.route("**/api/v1/tasks/*/candidates", r => r.fulfill({ json: [{
    id: "choice-" + row.updatedAt, title: "原盘-" + row.updatedAt, source: "telegram", transferType: "share",
    linkState: "uncertain", coverageKind: "season_pack", coveredEpisodeCount: 12,
  }] }));
}

test("旧待办无来源证据仅查看，不能通过手填作品或直接重试移动文件", async ({ page }) => {
  const row={id:"import:run-a:g1",kind:"import",ownerId:"run-a",itemId:"g1",title:"分组一",reason:"needs_identification",updatedAt:"r1",cursor:"c1"};
  await inbox(page,[row]);
  const group={groupId:"g1",folder:"电影/作品",query:"作品",status:"needs_identification",fileCount:1,revision:1,canImport:false,canRetry:false,candidates:[],files:[]};
  const writes:unknown[]=[];
  await page.route("**/api/v1/temp-import/**",r=>{
    const path=new URL(r.request().url()).pathname;
    if(r.request().method()==="POST")writes.push(r.request().postDataJSON());
    return r.fulfill({json:path.endsWith("/groups/g1")?group:path.endsWith("/groups")?{items:[group],total:1}:{runId:"run-a",state:"succeeded",counts:{needs_identification:1}}});
  });
  await page.goto("/jobs/decisions/import%3Arun-a%3Ag1?at=r1");
  await expect(page.getByText("当前没有可安全提交的操作。请核对原记录。")).toBeVisible();
  await expect(page.getByRole("button",{name:"本组入库"})).toHaveCount(0);
  await expect(page.getByRole("button",{name:"重试未执行项"})).toHaveCount(0);
  expect(writes).toEqual([]);
});

test("刷新候选换用新版本，确认展示风险，关闭重开只提交一次，返回保留资源游标", async ({ page }) => {
  const row = media();
  const second = { ...row, id: "media:two", ownerId: "two", cursor: "c2", title: "将夜 · S01E04", episode: 4 };
  const queries = await inbox(page, [row, second]);
  await candidates(page, row);
  await page.route("**/api/v1/tasks/one/candidates/refresh", r => {
    row.updatedAt = "r2";
    return r.fulfill({ json: { changed: true, task: { updatedAt: "r2" } } });
  });
  const writes: unknown[] = [];
  let finish!: () => void;
  const delay = new Promise<void>(resolve => { finish = resolve; });
  await page.route("**/api/v1/tasks/one/select-candidate", async r => {
    writes.push(r.request().postDataJSON());
    await delay;
    await r.fulfill({ json: {} });
  });
  await page.goto("/jobs/inbox?scope=resources");
  const open = page.locator('a[data-decision-id="media:one"]');
  await open.click();
  await page.getByRole("button", { name: "从资源库刷新" }).click();
  await expect(page).toHaveURL(/at=r2/);
  const pick = page.getByRole("button", { name: "选择资源", exact: true });
  await pick.click();
  const confirm = page.getByRole("dialog", { name: "确认获取所选资源" });
  for (const value of ["S01E03", "原盘-r2", "Telegram", "分享链接", "待核对", "12 集", "可能失败"]) {
    await expect(confirm).toContainText(value);
  }
  await confirm.getByRole("button", { name: "取消" }).click();
  expect(writes).toHaveLength(0);
  await pick.click();
  await confirm.getByRole("button", { name: "确认获取" }).click();
  await expect.poll(() => writes.length).toBe(1);
  await expect(page.getByRole("button", { name: "下一项" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await open.click();
  await expect(page.getByText(/正在提交选源/)).toBeVisible();
  await expect(pick).toHaveCount(0);
  finish();
  await expect(page.getByRole("link", { name: "查看任务结果" })).toBeVisible();
  expect(writes).toEqual([{ candidateId: "choice-r2", expectedDecisionAt: "r2", force: true, confirmReviewedNumbering: false }]);
  const back = page.getByRole("link", { name: /返回待办/ });
  await expect(back).toHaveCount(1);
  await page.getByRole("button", { name: "下一项" }).click();
  await expect(page.getByRole("heading", { name: /S01E04/ })).toBeVisible();
  queries.length = 0;
  await back.click();
  await expect(page).toHaveURL(/jobs\/inbox\?scope=resources&after=c1/);
  await expect.poll(() => queries.filter(p => p.get("cursor") === "c1").map(p => p.get("scope"))).toEqual(["resources"]);
  await expect(page.locator('a[data-decision-id="media:two"]')).toBeFocused();
});

test("待办消失后只读原回执，兼容带待办标识的旧书签", async ({ page }) => {
  const rows = [{ id: "recycle:e1", kind: "recycle", ownerId: "e1", title: "旧文件", reason: "recycle_review", updatedAt: "r1", cursor: "c1" }];
  await inbox(page, rows);
  const entry = { id: "e1", state: "review", path: "/fixture/old.mkv", version: 1, canKeep: true };
  await page.route("**/api/v1/storage/resources?*", r => r.fulfill({ json: { items: [entry], total: 1 } }));
  const writes: { operationId: string }[] = [];
  const reads: string[] = [];
  await page.route("**/api/v1/recycle-entries/e1/keep", r => {
    writes.push(r.request().postDataJSON());
    rows.length = 0;
    return r.fulfill({ json: {} });
  });
  await page.route("**/api/v1/recycle-entries/e1/operations/*?*", r => {
    reads.push(r.request().url());
    return r.fulfill({ json: { entry, result: { id: "e1", version: 2 } } });
  });
  await page.goto("/jobs/decisions/recycle%3Ae1?at=r1");
  await page.getByRole("button", { name: "保留文件" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "保留原文件" }).click();
  const receipt = page.getByText(/已确认保留文件/);
  await expect(receipt).toBeVisible();
  expect(page.url()).not.toContain("pending=");
  await page.reload();
  await expect(receipt).toBeVisible();
  await page.goto(page.url() + "&pending=recycle%3Ae1&decisionAt=r1");
  await expect(receipt).toBeVisible();
  await expect(page.getByRole("button", { name: "保留文件" })).toHaveCount(0);
  expect(writes).toHaveLength(1);
  expect(reads).toHaveLength(3);
  for (const url of reads) expect(url).toContain("/e1/operations/" + writes[0].operationId + "?decision=keep&version=1");
});

test("提交冲突后主动核对，不重放写入，完成只返回来源订阅", async ({ page }) => {
  const row = media();
  await inbox(page, [row]);
  await candidates(page, row);
  const versions: string[] = [];
  await page.route("**/api/v1/tasks/one/select-candidate", r => {
    versions.push(r.request().postDataJSON().expectedDecisionAt);
    if (versions.length === 1) {
      row.updatedAt = "r2";
      return r.fulfill({ status: 409, json: { detail: "候选已变化" } });
    }
    return r.fulfill({ json: {} });
  });
  await page.goto("/jobs/decisions/media%3Aone?at=r1&returnTo=%2Fsubscriptions%2Fsub-a%3Fepisode%3D1x3");
  const choose = page.getByRole("button", { name: "选择资源", exact: true });
  const confirm = page.getByRole("button", { name: "确认获取", exact: true });
  await choose.click();
  await confirm.click();
  await page.getByRole("button", { name: "重新核对待办" }).click();
  await expect(page).toHaveURL(/at=r2/);
  await choose.click();
  expect(versions).toEqual(["r1"]);
  await confirm.click();
  await expect(page.getByRole("link", { name: "查看任务结果" })).toBeVisible();
  await expect(page.getByRole("link", { name: "返回订阅" })).toHaveAttribute("href", "/subscriptions/sub-a?episode=1x3");
  await expect(page.getByRole("link", { name: "返回待办" })).toHaveCount(0);
  expect(versions).toEqual(["r1", "r2"]);
});

test("确认期间待办版本变化，停止选源并引导核对最新待办", async ({ page }) => {
  const row = media();
  await inbox(page, [row]);
  await candidates(page, row);
  let writes = 0;
  await page.route("**/api/v1/tasks/one/select-candidate", r => {
    writes++;
    return r.fulfill({ json: {} });
  });
  await page.goto("/jobs/decisions/media%3Aone?at=r1");
  await page.getByRole("button", { name: "选择资源", exact: true }).click();
  row.updatedAt = "r2";
  await page.getByRole("button", { name: "确认获取", exact: true }).click();
  await page.getByRole("link", { name: "查看最新待办" }).click();
  await expect(page.locator(".candidate strong")).toHaveText("原盘-r2");
  expect(writes).toBe(0);
});
