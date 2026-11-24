import { expect, test } from "@playwright/test";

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

// 剧集映射：一行一个 TMDB 条目，映射挂在算出它的那一行底下。
const mapping = {
  aliases: [{
    publisherSeason: 3,
    sourceTmdbId: null,
    segments: [{ publisherFrom: 1, publisherTo: 59, tmdbSeason: 1, tmdbEpisodeFrom: 107, episodeSpan: 59 }],
    state: "active",
    applied: true,
    source: "tmdb_group",
    summary: "发布组第 3 季 → TMDB 第 1 季第 107 集起（59 集）",
    basis: "剧集组第 3 段「质子篇」",
    reason: null,
    matches: [{ days: 1 }],
    alternatives: [],
  }],
  siblings: [{
    tmdbId: 292312, title: "将夜合集篇", originalTitle: null, firstAirDate: "2026-03-01",
    marker: "合集篇", state: "blocked", source: "tmdb_search", usedForDates: false,
    seasons: [{ season: 1, episodeCount: 26 }, { season: 2, episodeCount: 17 }],
    // 海报走 image.tmdb.org，那个 `**/api/v1/**` 路由拦不到它。给一个必然取不到
    // 的路径，正好把 PosterImage 的 onError 占位这条路也走一遍。
    posterURL: "https://image.tmdb.org/t/p/w200/e2e-missing.jpg",
  }],
  self: {
    tmdbId: 79008, title: "将夜",
    seasons: [{ season: 1, episodeCount: 200 }], seasonCount: 1,
  },
  pendingSeasons: [],
  probe: { state: "succeeded", jobId: "job-1", lastRunAt: "2026-09-06T10:00:00Z" },
};

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") return { authenticated: true, csrfToken: "test" };
      if (pathname === "/api/v1/system/status") return { components: { database: { ready: true } } };
      if (pathname === "/api/v1/jobs/track") return { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions") return [subscription];
      if (pathname === "/api/v1/subscriptions/sub-1") return subscription;
      if (pathname === "/api/v1/subscriptions/sub-1/season-aliases") return mapping;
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
  await page.goto("/subscriptions/sub-1");

  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeHidden();
  await page.getByRole("button", { name: "选源", exact: true }).click();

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

test("分集后的主操作区只留缺集核对，其余操作收进更多菜单", async ({ page }) => {
  await page.goto("/subscriptions/sub-1");

  const actions = page.getByRole("region", { name: "订阅操作" });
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

test("剧集映射一行一个 TMDB 条目，一个状态、一次点击", async ({ page }) => {
  // 合集篇的海报指向真实的 image.tmdb.org。不拦的话，onError 什么时候触发取决于
  // 那一刻的外网：慢到超过断言的等待窗口，img 就还在，下面的 toHaveCount(0) 拿到 1。
  // 在这里直接掐掉，占位图这条路走得确定，也不再发外网请求。
  await page.route("https://image.tmdb.org/**", (route) => route.abort());
  await page.goto("/subscriptions/sub-1");

  // 详情页正文里只剩一行描述，两块内容整个搬进了弹窗。
  await page.locator(".subscription-settings > summary").click();
  await expect(page.getByText("别名：剧集组第 3 段「质子篇」 · 同族 1 条")).toBeVisible();
  await expect(page.locator(".mapping-entry")).toHaveCount(0);

  await page.getByRole("region", { name: "订阅操作" }).getByRole("button", { name: "更多操作" }).click();
  await page.getByRole("menuitem", { name: "剧集映射" }).click();

  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading", { name: "剧集映射" })).toBeVisible();
  const entries = dialog.locator(".mapping-entry");
  await expect(entries).toHaveCount(2);
  // 本剧恒在第一行：所有映射的坐标都记在它的号下面。「本订阅」是个标签，不带按钮。
  await expect(entries.nth(0).locator("strong")).toHaveText("将夜");
  await expect(entries.nth(0).locator(".candidate-actions")).toHaveText("本订阅");
  await expect(entries.nth(0).getByRole("button")).toHaveCount(0);
  // 第一行说「这是哪一条」，第二行说「它和本订阅差在哪」。
  await expect(entries.nth(0)).toContainText("TMDB 79008 · 共一季 · S01E200");
  // 季号对照拆出来的具体落点是词典的内部结构，人不看也不点——一个字都不摆出来；
  // 但别名的依据（basis）是给人看的一句话，本订阅那一行理应显示。
  await expect(entries.nth(0)).not.toContainText("已作为别名映射");
  await expect(dialog).not.toContainText("发布组第 3 季");
  await expect(entries.nth(0)).toContainText("别名：剧集组第 3 段「质子篇」");
  // 判得死的算完就生效，没有第二次点击：「应用」二字在这个弹窗里搜不到。
  await expect(dialog).not.toContainText("应用");
  await expect(entries.nth(1)).toContainText("将夜合集篇 · 首播 2026-03-01 · 合集篇");
  await expect(entries.nth(1)).toContainText("TMDB 292312 · 共二季 · S01E26/S02E17");
  await expect(entries.nth(1)).toContainText("资源不归本订阅；集号和本订阅对不上，不参与推算");
  await expect(entries.nth(1).getByRole("button", { name: "放行" })).toBeVisible();
  await expect(entries.nth(1).getByRole("button", { name: "映射到订阅" })).toBeVisible();
  // 海报取不到时不能留个破图框：PosterImage 换成占位，img 整个不渲染。
  await expect(entries.nth(1).locator(".mapping-poster img")).toHaveCount(0);
  await expect(entries.nth(1).locator(".mapping-poster .poster-placeholder")).toBeVisible();
  // 探测在界面上点得到——它是这个功能唯一的启动方式。
  await expect(dialog.getByRole("button", { name: "重新探测" })).toBeVisible();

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
  await page.getByRole("button", { name: "全部来源 1" }).click();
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
