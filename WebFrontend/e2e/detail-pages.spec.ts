import { expect, test } from "@playwright/test";
import type { EpisodeWorkView, NativeEpisodePage } from "../src/types";

const subscription = {
  id: "sub-1",
  title: "将夜",
  tmdbId: 79008,
  kind: "tv",
  season: 1,
  status: "missing",
  activeTaskCount: 1,
  enabled: true,
  startEpisode: 1,
  episodes: [{ season: 1, episode: 6, status: "awaiting_selection", taskId: "task-6", canSelectCandidate: true }],
  resourceRefresh: {},
};

const candidate = {
  id: "cand-1",
  displayName: "将夜（2018）· S01E06",
  title: "名称：将夜\n链接：https://115cdn.com/s/test",
  transferType: "share",
  source: "测试频道",
  transferUrl: "https://115cdn.com/s/test",
  linkState: "unchecked",
  resolution: "1080p",
  publishedAt: "2026-08-10T12:00:00Z",
  sources: [{ sourceName: "测试频道", trustScore: 80 }],
};

const media = {
  id: "media-1",
  title: "花开锦绣",
  kind: "tv",
  libraryName: "电视剧",
  productionYear: 2026,
  status: "partial",
  presentEpisodeCount: 8,
  overview: "剧情简介",
  subscriptionTracked: false,
  episodes: [{ season: 1, episode: 1, title: "第一集", status: "in_library" }],
};

const resource = {
  id: "res-1",
  title: "Telegram 原始长标题",
  displayTitle: "花开锦绣（2026）",
  displayName: "花开锦绣（2026）· S01E01-E10",
  compactDisplayName: "花开锦绣（2026）· S01E01-E10",
  coverageLabel: "S01E01-E10",
  structuredKind: "tv",
  shareURL: "https://115cdn.com/s/test",
  shareURLWithAccess: "https://115cdn.com/s/test?password=8888",
  accessCode: "8888",
  providers: ["telegram"],
  sourceCount: 1,
  linkState: "unchecked",
  latestPublishedAt: "2026-08-10T12:00:00Z",
  canCheck: true,
  canRecheckPermanent: false,
  mediaBindings: [],
  validationEvents: [],
  origins: [{
    id: "origin-1", provider: "telegram", sourceName: "测试频道", title: "来源标题",
    trustScore: 80, enabled: true, stale: false, coverageLabel: "S01E01-E10",
    shareURL: "https://115cdn.com/s/test?password=8888",
  }],
};

function episodeWork(tmdbId: number, title: string, revision: number): EpisodeWorkView {
  return {
    seriesId: `series-${tmdbId}`, requestedTmdbId: tmdbId, primaryTmdbId: tmdbId, revision,
    executionState: "enabled", executionSupported: true, commandsEnabled: true,
    members: [{
      tmdbId, title, primary: true, metadataFresh: true, metadataComplete: true, metadataFetchedAt: "2026-10-31T00:00:00Z",
      nativeEpisodeCount: 1, mappedEpisodeCount: 1,
    }],
    associations: [],
  };
}

function nativeEpisodes(work: EpisodeWorkView, season: number, episode: number, title: string): NativeEpisodePage {
  return {
    tmdbId: work.requestedTmdbId, primaryTmdbId: work.primaryTmdbId, workRevision: work.revision,
    metadataRevision: 1, metadataFresh: true, metadataComplete: true,
    items: [{ native: { tmdbId: work.requestedTmdbId, season, episode }, title, airDate: null, mappingState: "mapped", reason: "resolved" }],
  };
}

const primaryWork = episodeWork(79008, "将夜", 7);
const secondaryWork = episodeWork(292312, "将夜合集篇", 3);

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") return { authenticated: true, csrfToken: "test" };
      if (pathname === "/api/v1/system/status") return { components: { database: { ready: true } } };
      if (pathname === "/api/v1/jobs/track") return { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions") return [subscription];
      if (pathname === "/api/v1/subscriptions/sub-1") return subscription;
      if (pathname === "/api/v1/episode-identities/79008") return primaryWork;
      if (pathname === "/api/v1/episode-identities/292312") return secondaryWork;
      if (pathname === "/api/v1/episode-identities/79008/episodes") return nativeEpisodes(primaryWork, 1, 54, "主条目第 54 集");
      if (pathname === "/api/v1/episode-identities/292312/episodes") return nativeEpisodes(secondaryWork, 2, 1, "合集篇第 1 集");
      if (pathname === "/api/v1/tasks/task-6/candidates") return [candidate];
      if (pathname === "/api/v1/library") return { items: [media], nextCursor: null };
      if (pathname === "/api/v1/library/options") return [];
      if (pathname === "/api/v1/library/media-1") return media;
      if (pathname === "/api/v1/resources") return { items: [resource], nextCursor: null };
      if (pathname === "/api/v1/resources/stats") {
        return { resourceCount: 1, availableCount: 0, uncheckedCount: 1, suspectedCount: 0, permanentInvalidCount: 0 };
      }
      if (pathname === "/api/v1/resources/media-options") return [];
      if (pathname === "/api/v1/resources/res-1") return resource;
      if (pathname === "/api/v1/telegram/stats") return { channelCount: 0, channelHealth: "ok" };
      return {};
    })();
    await route.fulfill({ contentType: "application/json", body: JSON.stringify(body) });
  });
});

test("订阅详情是二级页面，可从列表进入并返回", async ({ page }) => {
  await page.goto("/subscriptions");
  // 列表是海报墙，整张卡片就是入口——没有单独的「查看详情」按钮可点。
  await page.getByRole("button", { name: "将夜" }).click();

  await expect(page).toHaveURL(/\/subscriptions\/sub-1$/);
  await expect(page.getByRole("heading", { level: 1, name: "将夜" })).toBeVisible();
  await expect(page.locator(".dialog")).toHaveCount(0);
  await expect(page.getByText("分集状态")).toBeVisible();

  await page.getByRole("link", { name: "返回我的订阅" }).click();
  await expect(page).toHaveURL(/\/subscriptions$/);
});

test("缺集等待原因区分资源刷新、编号核对和自动重试", async ({ page }) => {
  const episodes = [
    { episode: 6, status: "waiting_resource", resourceWait: { reason: "no_verified_resource" } },
    { episode: 7, status: "waiting_resource", resourceWait: { reason: "source_numbering" } },
    { episode: 8, status: "pending_search", resourceWait: { reason: "link_backoff", retryAt: "2026-12-10T08:30:00+08:00" } },
  ].map(item => ({ ...item, season: 1, taskId: `task-${item.episode}`, aired: true, airState: "due" }));
  await page.route("**/api/v1/jobs?*", route => {
    const params = new URL(route.request().url()).searchParams;
    const items = episodes.map(item => ({
      ...item, id: `media:${item.taskId}`, title: `将夜 第 ${item.episode} 集`, module: "media",
      kind: "media_pipeline", subscriptionId: "sub-1", domainTaskId: item.taskId,
      state: item.resourceWait.reason === "source_numbering" ? "waiting_user"
        : item.resourceWait.retryAt ? "waiting_retry" : "waiting_resource",
      nextRunAt: item.resourceWait.retryAt,
    })).filter(item => params.get("states")?.split(",").includes(item.state)
      && (!params.has("attention") || item.resourceWait.reason === "source_numbering"));
    return route.fulfill({ json: { items } });
  });
  await page.route("**/api/v1/jobs/summary", route => route.fulfill({ json: {
    functions: { search: { waitingUser: 1, waitingResource: 1, waitingRetry: 1 } },
  } }));
  await page.route("**/api/v1/subscriptions/sub-1", route => route.fulfill({ json: { ...subscription, episodes } }));
  const refreshes: string[] = [];
  await page.route("**/api/v1/subscriptions/sub-1/prewarm", route => {
    refreshes.push(route.request().method());
    return route.fulfill({ json: { enqueued: 1 } });
  });

  await page.goto("/jobs?state=waiting");
  await expect(page.getByText("暂无已核对资源")).toBeVisible();
  await expect(page.getByText("资源链接已判为失效")).toBeVisible();
  await expect(page.getByText(/^重试时间/)).toBeVisible();
  await expect(page.getByRole("button", { name: "核对资源编号" })).toHaveCount(0);
  await page.getByRole("button", { name: "待我处理 1" }).click();
  await page.getByLabel("按处理原因筛选").selectOption("episode_mapping");
  await expect(page).toHaveURL(/state=attention&attention=episode_mapping$/);
  await expect(page.getByText("暂无已核对资源")).toHaveCount(0);
  await page.route("**/api/v1/jobs/media%3Atask-7", route => route.fulfill({ json: {
    id: "media:task-7", domainTaskId: "task-7", module: "media", kind: "media_pipeline",
    title: "将夜 第 7 集", subscriptionId: "sub-1", season: 1, episode: 7,
    state: "waiting_user", resourceWait: { reason: "source_numbering" },
  } }));
  await page.getByRole("button", { name: /将夜 第 7 集/ }).click();
  await page.getByRole("button", { name: "核对资源编号" }).click();
  await expect(page.getByRole("dialog", { name: "剧集映射" })).toBeVisible();
  await expect(page).toHaveURL(/episode=1x7&action=mapping$/);
  await page.getByRole("button", { name: "关闭", exact: true }).click();

  const filter = page.getByRole("group", { name: "分集筛选" });
  await filter.getByRole("button", { name: "需要处理" }).click();
  await expect(page.getByText("S01E07")).toBeVisible();
  await expect(page.getByText("S01E06")).toHaveCount(0);
  await expect(page.getByText("S01E08")).toHaveCount(0);
  await filter.getByRole("button", { name: "等待中" }).click();
  await expect(page.getByText("S01E06")).toBeVisible();
  await expect(page.getByText(/资源链接已判为失效.*重试时间/)).toBeVisible();
  await expect(page.getByText("S01E07")).toHaveCount(0);
  expect(refreshes).toEqual([]);
  await page.getByRole("button", { name: "更多操作", exact: true }).click();
  await page.getByRole("menuitem", { name: /^资源刷新/ }).click();
  await expect(page.getByText("刷新已开始")).toBeVisible();
  expect(refreshes).toEqual(["POST"]);
});

test("缺集核对结束后才刷新当前订阅", async ({ page }) => {
  let completed = false;
  let detailReads = 0;
  let trackerReads = 0;
  await page.route("**/api/v1/subscriptions/sub-1", (route) => {
    detailReads += 1;
    const episodes = completed ? [...subscription.episodes, { season: 1, episode: 7, status: "pending_search" }] : subscription.episodes;
    return route.fulfill({ json: { ...subscription, episodes } });
  });
  await page.route("**/api/v1/subscriptions/sub-1/reconcile", (route) => route.fulfill({
    status: 202, json: { jobId: "recon-1" },
  }));
  await page.route("**/api/v1/jobs/track?**", (route) => {
    trackerReads += 1;
    return route.fulfill({ json: { items: [{
      id: "job:recon-1", kind: "subscription_reconcile", module: "system", subscriptionId: "sub-1",
      title: "订阅缺集核对", state: completed ? "succeeded" : "running",
    }], missingIds: [] } });
  });

  await page.goto("/subscriptions/sub-1?ep=all");
  await page.getByRole("button", { name: "缺集核对" }).click();
  await expect(page.getByText("已安排核对")).toBeVisible();
  await expect.poll(() => trackerReads).toBeGreaterThan(0);
  expect(detailReads).toBe(1);
  completed = true;
  await expect(page.getByText("S01E07")).toBeVisible();
  expect(detailReads).toBe(2);
});

test("任务链接带来的分集参数会定位到对应分集", async ({ page }) => {
  await page.goto("/subscriptions/sub-1?episode=1x6");

  const focused = page.locator(".episode.is-focused");
  await expect(focused).toHaveCount(1);
  await expect(focused).toHaveAttribute("data-episode", "1x6");
});

test("选源在弹窗里选择候选资源", async ({ page }) => {
  await page.goto("/subscriptions/sub-1?episode=1x6&task=task-6&action=candidates");

  const dialog = page.getByRole("dialog");

  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("heading", { name: "为 S01E06 选择资源" })).toBeVisible();
  await expect(dialog.getByText("将夜（2018）· S01E06")).toBeVisible();
  // The browser moves focus into the modal, which is the whole reason for
  // using a native dialog instead of an in-page section.
  await expect(dialog).toContainText("测试频道");
  expect(await dialog.evaluate((node) => node.contains(document.activeElement))).toBe(true);

  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  // The episode stays in the URL so the grid keeps the card highlighted.
  await expect(page).toHaveURL(/\?episode=1x6$/);
  await expect(page.locator(".episode.is-focused")).toHaveCount(1);
});

test("弹窗点击遮罩关闭，点击内容不关闭", async ({ page }) => {
  await page.goto("/subscriptions/sub-1?episode=1x6&task=task-6&action=candidates");

  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByText("将夜（2018）· S01E06").click();
  await expect(dialog).toBeVisible();

  if (page.viewportSize()!.width < 768) await dialog.getByRole("button", { name: "关闭", exact: true }).click();
  else await page.mouse.click(4, 4);
  await expect(dialog).toBeHidden();
});

test("订阅主操作区只留缺集核对，其余操作收进更多菜单", async ({ page }) => {
  await page.goto("/subscriptions/sub-1");

  const actions = page.locator("main .page-actions");
  await expect(actions.getByRole("button", { name: "缺集核对" })).toBeVisible();
  for (const label of ["资源刷新", "剧集映射", "重跑整条订阅", "归档"]) {
    await expect(actions.getByRole("button", { name: label })).toHaveCount(0);
  }

  await actions.getByRole("button", { name: "更多操作" }).click();
  const menu = page.getByRole("menu");
  // 危险操作排最后，别的按「常做程度」排；剧集映射是偶尔要人定夺的一件事。
  await expect(menu.getByRole("menuitem")).toHaveText([
    /^资源刷新/,
    /^剧集映射/,
    /^暂停订阅/,
    /^重跑整条订阅/,
    /^归档/,
  ]);
  // 菜单项各带一句人话，说清楚这一下动的是哪一部、动到哪一步。
  await expect(menu.getByText("只为这一部向 PanSou 查一轮，补充候选资源；不动 115。")).toBeVisible();
  await menu.getByRole("menuitem", { name: "资源刷新" }).focus();
  await page.keyboard.press("ArrowDown");
  await expect(menu.getByRole("menuitem", { name: "剧集映射" })).toBeFocused();

  await page.keyboard.press("Escape");
  await expect(page.getByRole("menu")).toHaveCount(0);
  await expect(actions.getByRole("button", { name: "更多操作" })).toBeFocused();
});

test("从订阅详情选择跨编号剧集，确认后保存作品关联", async ({ page }) => {
  await page.route("**/api/v1/episode-identities/associations/*", (route) =>
    route.fulfill({ json: { id: "association-1", state: "active", revision: 1, rematch: 2, held: 1, unchanged: 3 } }));
  await page.goto("/subscriptions/sub-1");
  await page.getByText("订阅设置与资源状态", { exact: true }).click();
  await expect(page.getByText("主 TMDB 79008", { exact: true })).toBeVisible();
  await expect(page.getByRole("region", { name: "作品与逐集对应" })).toHaveCount(0);

  await page.locator("main .page-actions").getByRole("button", { name: "更多操作" }).click();
  await page.getByRole("menuitem", { name: "剧集映射" }).click();

  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading", { name: "剧集映射" })).toBeVisible();
  await expect(dialog.getByText("整理使用主 TMDB 79008 的原生编号")).toBeVisible();
  await dialog.getByLabel("另一条目的 TMDB ID").fill("292312");
  await dialog.getByRole("button", { name: "读取另一条目" }).click();
  await dialog.getByRole("region", { name: "来源原生编号" }).getByRole("button", { name: "S02E01 · 合集篇第 1 集" }).click();
  await dialog.getByRole("region", { name: "主 TMDB 原生编号" }).getByRole("button", { name: "S01E54 · 主条目第 54 集" }).click();
  await dialog.getByRole("button", { name: "加入该集对应" }).click();
  await expect(dialog.getByRole("list", { name: "待确认逐集对应" })).toContainText("S02E01 → S01E54");

  const save = dialog.getByRole("button", { name: "保存作品关联" });
  await expect(save).toBeDisabled();
  await dialog.getByRole("checkbox", { name: /保留主 TMDB 79008/ }).check();
  const [request] = await Promise.all([
    page.waitForRequest((request) => request.method() === "PUT" && request.url().includes("/episode-identities/associations/")),
    save.click(),
  ]);
  expect(request.postDataJSON()).toEqual({
    primaryTmdbId: 79008, secondaryTmdbId: 292312, confirmedPrimaryTmdbId: 79008,
    expectedPrimaryRevision: 7, expectedSecondaryRevision: 3,
    pairs: [
      { source: { tmdbId: 292312, season: 2, episode: 1 }, target: { tmdbId: 79008, season: 1, episode: 54 } },
    ],
  });
  await expect(dialog.getByText("作品关联已保存。待重新匹配 2 项，暂停核对 1 项，未受影响 3 项。")).toBeVisible();

  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
});

test("媒体详情是二级页面，返回时保留筛选条件", async ({ page }) => {
  await page.goto("/library?kind=tv");
  await page.getByRole("button", { name: /花开锦绣/ }).click();

  await expect(page).toHaveURL(/\/library\/media-1\?kind=tv$/);
  await expect(page.getByRole("heading", { level: 1, name: "花开锦绣" })).toBeVisible();
  await expect(page.locator(".dialog")).toHaveCount(0);

  // The old drawer kept the list's filters simply by never leaving it; the page
  // has to carry them back itself.
  await page.getByRole("link", { name: "返回媒体库" }).click();
  await expect(page).toHaveURL(/\/library\?kind=tv$/);
});

test("资源详情是二级页面，分页游标不随详情返回", async ({ page }) => {
  await page.goto("/resources");
  await page.getByRole("button", { name: /^花开锦绣（2026）· S01E01-E10/ }).click();

  await expect(page).toHaveURL(/\/resources\/res-1$/);
  await expect(page.getByRole("heading", { level: 1, name: "花开锦绣（2026）· S01E01-E10" })).toBeVisible();
  await expect(page.locator(".dialog")).toHaveCount(0);
  await page.getByRole("tab", { name: "全部来源 1" }).click();
  await expect(page.getByText("测试频道")).toBeVisible();

  await page.getByRole("link", { name: "返回资源检索" }).click();
  await expect(page).toHaveURL(/\/resources$/);
});

test("三个页面的旧抽屉链接都重定向到二级页面", async ({ page }) => {
  await page.goto("/subscriptions?id=sub-1");
  await expect(page).toHaveURL(/\/subscriptions\/sub-1$/);

  await page.goto("/library?id=media-1");
  await expect(page).toHaveURL(/\/library\/media-1$/);

  await page.goto("/resources?id=res-1");
  await expect(page).toHaveURL(/\/resources\/res-1$/);
});
