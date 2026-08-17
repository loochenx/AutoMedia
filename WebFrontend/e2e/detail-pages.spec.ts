import { expect, test } from "@playwright/test";

const subscription = {
  id: "sub-1",
  title: "将夜",
  kind: "tv",
  season: 1,
  status: "missing",
  activeTaskCount: 1,
  enabled: true,
  startEpisode: 1,
  episodes: [{ season: 1, episode: 6, status: "missing" }],
  resourceRefresh: {},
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

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") return { authenticated: true, csrfToken: "test" };
      if (pathname === "/api/v1/system/status") return { components: { database: { ready: true } } };
      if (pathname === "/api/v1/jobs/track") return { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions") return [subscription];
      if (pathname === "/api/v1/subscriptions/sub-1") return subscription;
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
  await page.getByRole("button", { name: "查看详情" }).click();

  await expect(page).toHaveURL(/\/subscriptions\/sub-1$/);
  await expect(page.getByRole("heading", { level: 1, name: "将夜" })).toBeVisible();
  await expect(page.locator(".drawer")).toHaveCount(0);
  await expect(page.getByText("分集状态")).toBeVisible();

  await page.getByRole("link", { name: "返回我的订阅" }).click();
  await expect(page).toHaveURL(/\/subscriptions$/);
});

test("任务链接带来的分集参数会定位到对应分集", async ({ page }) => {
  await page.goto("/subscriptions/sub-1?episode=1x6");

  const focused = page.locator(".episode.is-focused");
  await expect(focused).toHaveCount(1);
  await expect(focused).toHaveAttribute("data-episode", "1x6");
});

test("媒体详情是二级页面，返回时保留筛选条件", async ({ page }) => {
  await page.goto("/library?kind=tv");
  await page.getByRole("button", { name: /花开锦绣/ }).click();

  await expect(page).toHaveURL(/\/library\/media-1\?kind=tv$/);
  await expect(page.getByRole("heading", { level: 1, name: "花开锦绣" })).toBeVisible();
  await expect(page.locator(".drawer")).toHaveCount(0);

  // The drawer kept the list's filters simply by never leaving it; the page
  // has to carry them back itself.
  await page.getByRole("link", { name: "返回媒体库" }).click();
  await expect(page).toHaveURL(/\/library\?kind=tv$/);
});

test("资源详情是二级页面，分页游标不随详情返回", async ({ page }) => {
  await page.goto("/resources");
  await page.getByRole("button", { name: "花开锦绣（2026）· S01E01-E10" }).first().click();

  await expect(page).toHaveURL(/\/resources\/res-1$/);
  await expect(page.getByRole("heading", { level: 1, name: "花开锦绣（2026）· S01E01-E10" })).toBeVisible();
  await expect(page.locator(".drawer")).toHaveCount(0);
  await page.getByRole("button", { name: "全部来源 1" }).click();
  await expect(page.getByText("测试频道")).toBeVisible();

  await page.getByRole("link", { name: "返回网络资源库" }).click();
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
