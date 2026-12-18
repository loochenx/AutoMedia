import { expect, test as base, type Request } from "@playwright/test";

// Release acceptance is deliberately local: admin pages must not be able to send
// a stray request to a real provider, NAS, player, or sidecar. Unknown API reads
// return fixture data (never route.continue); unknown writes are both blocked and
// fail the test. Only the one test exercising the search receipt allows one POST.
type ApiRead = (path: string, url: URL) => unknown;
type SafeApi = {
  onRead: (fn: ApiRead) => void;
  onWrite: (path: string, fn: (request: Request) => unknown) => void;
  writes: string[];
};
const test = base.extend<{ safeApi: SafeApi }>({
  safeApi: [async ({ context, baseURL }, use) => {
    const origin = new URL(baseURL || "").origin;
    if (!["localhost", "127.0.0.1", "[::1]"].includes(new URL(origin).hostname)) {
      throw new Error("UX acceptance requires a loopback preview server");
    }
    const violations: string[] = [], writes: string[] = [];
    const readers: ApiRead[] = [];
    const writers = new Map<string, (request: Request) => unknown>();
    await context.route("**/*", async route => {
      const req = route.request(), url = new URL(req.url());
      const path = decodeURIComponent(url.pathname);
      if (url.origin !== origin || /^\/(?:play|stream|redirect)(?:\/|$)/i.test(path)) {
        violations.push(req.method() + " " + path);
        return route.abort();
      }
      if (!path.startsWith("/api/")) {
        if (req.method() === "GET" && !["media", "websocket"].includes(req.resourceType())) return route.continue();
        violations.push(req.method() + " " + path); return route.abort();
      }
      if (req.method() !== "GET") {
        writes.push(req.method() + " " + path);
        if (req.method() === "POST" && writers.has(path)) return route.fulfill({ json: writers.get(path)!(req) });
        violations.push(req.method() + " " + path); return route.fulfill({ status: 405, json: {} });
      }
      for (const read of readers) {
        const json = read(path, url);
        if (json !== undefined) return route.fulfill({ json });
      }
      const common: Record<string, unknown> = {
        "/api/v1/auth/session": { authenticated: true, csrfToken: "fixture" },
        "/api/v1/system/connections": { pan115: [] },
        "/api/v1/jobs/track": { items: [], missingIds: [] },
        "/api/v1/jobs": { items: [], nextCursor: null },
        "/api/v1/jobs/summary": { decisionInbox: true, decisionDeepLinks: true, functions: {}, modules: {}, queues: [], queue: {} },
        "/api/v1/notifications": { decisionInbox: true, decisionDeepLinks: true, unread: 0, items: [], conditions: [] },
      };
      return route.fulfill({ json: common[path] ?? {} });
    });
    await use({ onRead: fn => readers.unshift(fn), onWrite: (path, fn) => writers.set(path, fn), writes });
    expect(violations, "fixture attempted an external request or an unwanted write").toEqual([]);
  }, { auto: true }],
});
test.use({ serviceWorkers: "block" });

const scoped = "/subscriptions/gaps?subscriptionId=qa-sub&season=2&episode=3&filter=review";
const fixtureGap = {
  subscriptionId: "qa-sub", title: "隔离剧集", season: 2, episode: 3, group: "review",
  reason: "请选择候选", requiresDecision: true, decisionLabel: "选择资源", taskId: "qa-three", searches: [], canSearch: false,
};
const fixtureDecision = { id: "media:qa-three", ownerId: "qa-three", kind: "media", itemId: null,
  subscriptionId: "qa-sub", season: 2, episode: 3, title: "隔离剧集 S02E03", reason: "candidate_selection",
  cursor: "qa-cursor", updatedAt: "2026-12-18T00:00:00Z" };
const fixtureJob = {
  id: "media:qa-three", kind: "media_pipeline", module: "media", title: "隔离剧集 S02E03",
  state: "waiting_user", pipelineState: "awaiting_selection", subscriptionId: "qa-sub", domainTaskId: "qa-three",
  season: 2, episode: 3, events: [], relatedTasks: [], children: [],
};
const list = { counts: { all: 1, waiting: 0, unavailable: 0, review: 1, processing: 0 }, total: 1, inventoryBlocked: 0, outcomes: [] };

test("缺集→单集决策→刷新→返回，保持原集和筛选且没有写入", async ({ page, safeApi }) => {
  safeApi.onRead((p, u) => {
    if (p === "/api/v1/subscriptions/gaps") return {
      ...list, items: [fixtureGap], scope: { subscriptionId: "qa-sub", season: 2, episode: Number(u.searchParams.get("episode")) || null },
    };
    if (p === "/api/v1/jobs/media:qa-three") return fixtureJob;
    if (p === "/api/v1/reviews/inbox") return {items:[fixtureDecision], total:1, asOf:"2026-12-18", nextCursor:null};
  });
  await page.goto(scoped);
  const item = page.getByRole("article", { name: /隔离剧集/ });
  await item.getByRole("link", { name: /选择资源|处理待办/ }).click();
  await expect(page).not.toHaveURL(/\/subscriptions\/gaps\?/);
  await page.reload();
  await page.getByRole("link", { name: /返回缺集/ }).click();
  await expect(page).toHaveURL(u => u.pathname === "/subscriptions/gaps"
    && u.searchParams.get("subscriptionId") === "qa-sub" && u.searchParams.get("episode") === "3"
    && u.searchParams.get("season") === "2" && u.searchParams.get("filter") === "review");
  await expect(item).toBeVisible();
});

test("库存筛选不漏已播但转存中或等资源的缺集，不算未播和已入库", async ({ page, safeApi }) => {
  const title = "库存口径隔离验证";
  safeApi.onRead(p => p.endsWith("/subscriptions/qa-stock") ? {
    id: "qa-stock", kind: "tv", title, tmdbId: 77, season: 1, enabled: true, status: "missing", inventoryState: "current",
    startEpisode: 1, missingCount: 2, activeTaskCount: 2, tasks: [], resourceRefresh: {},
    episodes: [
      { episode: 1, airState: "due", inventoryState: "missing", status: "transferring", taskId: "qa-one" },
      { episode: 2, airState: "due", inventoryState: "missing", status: "waiting_resource", taskId: "qa-two" },
      { episode: 3, airState: "scheduled", inventoryState: "missing", status: "not_aired" },
      { episode: 4, airState: "due", inventoryState: "present", status: "completed", deliveryReceipt: { verifiedAt: "2026-12-18" } },
    ].map(e => ({ ...e, season: 1, aired: e.airState === "due" })),
  } : undefined);
  await page.goto("/subscriptions/qa-stock?ep=pending");
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
  await expect(page.locator("[data-episode]")).toHaveCount(2);
  for (const n of [1, 2]) await expect(page.locator('[data-episode="1x' + n + '"]')).toBeVisible();
  for (const n of [3, 4]) await expect(page.locator('[data-episode="1x' + n + '"]')).toHaveCount(0);
});

test("待办旧入口与主入口指向相同决定，原页面不放第二个顶级待办", async ({ page, safeApi }) => {
  const id = fixtureDecision.id;
  safeApi.onRead(p => p === "/api/v1/reviews/inbox" ? { items: [
    fixtureDecision,
  ], total: 1, asOf: "2026-12-18", nextCursor: null } : undefined);
  let canonical = "";
  for (const url of ["/jobs?state=attention", "/jobs?view=reviews"]) {
    await page.goto(url);
    const item = page.locator("[data-decision-id]").filter({ visible: true });
    await expect(item).toHaveCount(1);
    await expect(item).toHaveAttribute("data-decision-id", id);
    await expect(page).toHaveURL(u => u.pathname === "/jobs" && u.searchParams.get("state") === "attention"
      && (url.includes("reviews") ? u.searchParams.get("scope") === "resources" : true));
    const href = await item.getAttribute("href");
    expect(href).toBeTruthy();
    if (!canonical) canonical = href!;
    else expect(href).toBe(canonical);
    await expect(page.locator(".module-section-nav").getByRole("link", { name: "资源待确认", exact: true })).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  }
});

test("本页补搜只受理一次；刷新后能进入同一份结果", async ({ page, safeApi }) => {
  const jobId = "qa-search-receipt";
  const postPath = "/api/v1/subscriptions/gaps/refresh";
  let accepted = false;
  safeApi.onRead(p => {
    if (p === "/api/v1/subscriptions/gaps") return { ...list, counts: { ...list.counts, waiting: 1, review: 0 }, items: [
      { ...fixtureGap, group: "waiting", requiresDecision: false, reason: "等待来源", canSearch: !accepted,
        episodeWork: accepted ? { jobId, state: "running", kind: "search" } : null },
    ] };
    if (p === "/api/v1/jobs/" + jobId) return { id: jobId, kind: "job", state: "running", title: "本轮补搜结果", events: [] };
  });
  safeApi.onWrite(postPath, req => {
    expect(req.postDataJSON().taskIds).toEqual(["qa-three"]);
    accepted = true; return { acceptedCount: 1, jobId };
  });
  await page.goto("/subscriptions/gaps?filter=waiting");
  await page.getByRole("button", { name: "补搜本页" }).click();
  await page.getByRole("button", { name: "开始补搜" }).click();
  const receipt = page.locator('a[href*="' + jobId + '"]:visible');
  await expect(receipt).toHaveCount(1);
  await page.reload();
  await expect(receipt).toHaveCount(1);
  await receipt.click();
  await expect(page.getByRole("heading", { name: "本轮补搜结果" })).toBeVisible();
  expect(safeApi.writes).toEqual(["POST " + postPath]);
});

test("原转存核对默认仅呈现用户原因，原始追踪条目不抢占页面", async ({ page, safeApi }) => {
  const title = "原转存确认隔离样本";
  const marker = "qa-private-trace-37";
  safeApi.onRead(p => {
    if (p === "/api/v1/jobs/qa-original") return { ...fixtureJob, id: "qa-original", title, state: "failed",
      pipelineState: "failed", error: { code: "transfer_timeout", message: "原转存结果尚未确认" } };
    if (p === "/api/v1/jobs/qa-original/diagnostics") return {
      entries: [{ id: marker, source: "transfer", stage: "pending_probe", state: "pending", code: "queue_wait" }],
    };
  });
  await page.goto("/jobs/qa-original");
  await expect(page.getByRole("heading", { name: title })).toBeVisible();
  await expect(page.getByText("原转存结果尚未确认", { exact: true })).toBeVisible();
  await page.waitForLoadState("networkidle");
  await expect(page.getByText(marker, { exact: true })).toBeHidden();
});
