import { expect, test } from "@playwright/test";
import { requestIdV4, serveLanHttp } from "./lanHttp";
import { installMobileFixtures } from "./mobileFixtures";

test("局域网 HTTP 按集补搜并管理新增的来源", async ({ page, baseURL }) => {
  const gotoLan = await serveLanHttp(page, baseURL);
  await installMobileFixtures(page);
  let accepted = false;
  await page.route("**/api/v1/jobs/media%3Aone", route => route.fulfill({ json: {
    id: "media:one", domainTaskId: "one", kind: "media_pipeline", title: "将夜 S01E02",
    state: "waiting_resource", canSearchGap: !accepted, events: [],
    episodeWork: accepted ? { jobId: "refresh", state: "running", kind: "search", updatedAt: "2026-12-15T10:00:00Z" } : null,
  } }));
  await page.route("**/api/v1/subscriptions/gaps/refresh", async route => {
    accepted = true;
    await route.fulfill({ json: { jobId: "refresh", acceptedCount: 1 } });
  });
  await gotoLan("/jobs/media%3Aone");
  const request = page.waitForRequest("**/api/v1/subscriptions/gaps/refresh");
  await page.getByRole("button", { name: "补搜本集", exact: true }).click();
  expect((await request).postDataJSON()).toEqual({ taskIds: ["one"], deep: false, requestId: expect.stringMatching(requestIdV4) });
  await expect(page.getByText("正在查找资源")).toBeVisible();
  await page.reload();
  await expect(page.getByText("正在查找资源")).toBeVisible();
  await expect(page.getByRole("button", { name: "补搜本集" })).toHaveCount(0);
  let saved: object | undefined;
  await page.route("**/api/v1/external-sources", route => {
    if (route.request().method() === "GET") return route.fulfill({ json: saved ? [saved] : [] });
    expect(route.request().postDataJSON()).toEqual({
      name: "公开订阅", url: "https://example.org/feed", kind: "rss", enabled: true, enclosurePath: "/download",
    });
    saved = { id: "enclosure-feed", name: "公开订阅", kind: "rss", enabled: true, address: "https://example.org",
      tokenConfigured: false, enclosureEnabled: true, resourceCount: 0, unsupportedCount: 0 };
    return route.fulfill({ json: saved });
  });
  await gotoLan("/config?tab=sources");
  await page.getByRole("button", { name: "添加来源" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("名称").fill("公开订阅");
  await dialog.getByLabel("类型").selectOption("rss");
  await dialog.getByLabel("完整地址").fill("https://example.org/feed");
  await dialog.getByText("种子附件（可选）").click();
  await expect(dialog.getByRole("switch", { name: "读取种子附件的文件清单" })).not.toBeChecked();
  await dialog.getByRole("switch", { name: "读取种子附件的文件清单" }).check();
  await expect(dialog.getByRole("button", { name: "保存来源" })).toBeDisabled();
  await dialog.getByLabel("允许的附件路径").fill("/download");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await dialog.getByRole("button", { name: "保存来源" }).click();
  await expect(page.getByText("已保存来源")).toBeVisible();
  await page.getByRole("article", { name: "公开订阅" }).getByRole("button", { name: "编辑" }).click();
  await dialog.getByText("种子附件 · 已启用").click();
  await expect(dialog.getByLabel("允许的附件路径")).toHaveValue("");
  await expect(dialog.getByRole("switch", { name: "读取种子附件的文件清单" })).toBeChecked();
});

test("核对缺集时显示独立渠道回执与换源建议", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 1, searchable: 0, inventoryBlocked: 0,
    counts: { all: 1, unavailable: 0, waiting: 0, review: 1, processing: 0 },
    outcomes: [{ source: "rss", name: "测试频道", indexed: 1, delivered: 0 },
      { source: "telegram", name: null, indexed: 1, delivered: 3 }],
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2, taskId: "one",
      group: "review", reason: "原转存清单确认缺少本集，换源需确认", canSearch: false,
      alternatives: [{ source: "rss", resolution: "1080p", kind: "magnet" }],
      firstSeenAt: null, nextSearchAt: null, searches: [{source:"PanSou",scope:"深度搜索",query:"将夜",status:"缓存有效",hits:17,checkedAt:"2026-12-25T00:00:00Z"}] }],
  } }));
  await page.goto("/subscriptions/gaps");
  await page.getByText("检索记录 · 1").click();
  await expect(page.getByText(/本次查询返回 17 条/)).toBeVisible();
  await expect(page.getByText("推荐来源 · RSS / Atom 1080p 磁力")).toBeVisible();
  await expect(page.getByRole("button", { name: "补搜本页" })).toHaveCount(0);
  await page.getByText("渠道补集效果").click();
  await expect(page.getByRole("row", { name: /测试频道.*1 集.*0 集/ })).toBeVisible();
  await expect(page.getByRole("row", { name: /Telegram.*1 集.*3 集/ })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("没有缺集时也能按需核查已入库编号", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 0, searchable: 0, inventoryBlocked: 0, items: [], outcomes: [],
    counts: { all: 0, unavailable: 0, waiting: 0, review: 0, processing: 0 },
  } }));
  const offsets: string[] = [];
  await page.route("**/api/v1/subscriptions/gaps/numbering-audit?*", route => {
    const offset = new URL(route.request().url()).searchParams.get("offset")!;
    offsets.push(offset);
    return route.fulfill({ json: { total: 31, items: [{ taskId: "old", title: "将夜",
      declaredSeason: 2, outputSeason: 1, episode: offset === "0" ? 1 : 31 }] } });
  });
  await page.goto("/subscriptions/gaps");
  await expect(page.getByText("暂无已确认的缺集")).toBeVisible();
  expect(offsets).toEqual([]);
  await page.getByText("已入库编号核查").click();
  await expect(page.getByText("原编号 S02E01 · 入库 S01E01")).toBeVisible();
  await expect(page.getByRole("link", { name: "查看任务" })).toHaveAttribute("href", "/jobs/media%3Aold");
  await page.getByRole("button", { name: "下一页" }).click();
  await expect(page.getByText("原编号 S02E31 · 入库 S01E31")).toBeVisible();
  expect(offsets).toEqual(["0", "30"]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("缺集列表缩减后从旧页码一键返回现有结果", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => {
    const offset = new URL(route.request().url()).searchParams.get("offset");
    return route.fulfill({ json: {
      total: 1, searchable: 1, inventoryBlocked: 0,
      counts: { all: 1, unavailable: 1, waiting: 0, review: 0, processing: 0 },
      items: offset === "0" ? [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2, taskId: "one",
        group: "unavailable", reason: "尚未找到本集资源", canSearch: true, searches: [] }] : [],
    } });
  });
  await page.goto("/subscriptions/gaps?offset=60");
  await expect(page.getByText("本页已无缺集")).toBeVisible();
  await expect(page.getByText("第 3 / 1 页 · 共 1 条")).toHaveCount(0);
  await page.getByRole("button", { name: "返回第一页" }).click();
  await expect(page.getByText("将夜 · S01E02")).toBeVisible();
});

test("局域网 HTTP 补搜受理后响应断开，只查原请求不重发", async ({ page, baseURL }) => {
  const gotoLan = await serveLanHttp(page, baseURL);
  await installMobileFixtures(page);
  let writes = 0;
  let requestId = "";
  const accepted = () => ({ jobId: "search-1", acceptedCount: 1 });
  await page.route("**/api/v1/jobs/media%3Aone", route => route.fulfill({ json: {
    id: "media:one", domainTaskId: "one", kind: "media_pipeline", title: "将夜 S01E02",
    state: "waiting_resource", canSearchGap: writes === 0, events: [],
    episodeWork: writes ? { jobId: "search-1", state: "queued", kind: "search", updatedAt: "2026-12-15T10:00:00Z" } : null,
  } }));
  await page.route("**/api/v1/subscriptions/gaps/refresh", route => {
    writes++;
    requestId = route.request().postDataJSON().requestId;
    expect(requestId).toMatch(requestIdV4);
    return route.abort("connectionreset");
  });
  await page.route("**/api/v1/subscriptions/gaps/refresh/*", route => {
    expect(new URL(route.request().url()).pathname.split("/").at(-1)).toBe(requestId);
    return route.fulfill({ json: accepted() });
  });
  await gotoLan("/jobs/media%3Aone");
  await page.getByRole("button", { name: "补搜本集" }).click();
  await expect(page.getByText("补搜已排队")).toBeVisible();
  await expect(page.getByRole("button", { name: "补搜本集" })).toHaveCount(0);
  expect(writes).toBe(1);
});
