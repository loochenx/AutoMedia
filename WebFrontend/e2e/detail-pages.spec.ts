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

test.beforeEach(async ({ page }) => {
  await page.route("**/api/v1/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const body = (() => {
      if (pathname === "/api/v1/auth/session") return { authenticated: true, csrfToken: "test" };
      if (pathname === "/api/v1/system/status") return { components: { database: { ready: true } } };
      if (pathname === "/api/v1/jobs/track") return { items: [], missingIds: [] };
      if (pathname === "/api/v1/subscriptions") return [subscription];
      if (pathname === "/api/v1/subscriptions/sub-1") return subscription;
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

  await page.mouse.click(4, 4);
  await expect(dialog).toBeHidden();
});

test("页头承接订阅操作，归档收在更多菜单里", async ({ page }, info) => {
  await page.goto("/subscriptions/sub-1");

  // The page header sits inside <main>, so it carries no banner role.
  const header = page.locator(".page-header");
  const narrow = (info.project.use.viewport?.width || 1440) <= 700;
  // 归档任何宽度下都不摆在页头上。
  await expect(page.getByRole("button", { name: "归档" })).toHaveCount(0);

  if (narrow) {
    // 手机上只留主操作：四个按钮平分 390pt，每个都读不完自己的名字。
    await expect(header.getByRole("button", { name: "重新执行订阅" })).toBeVisible();
    await expect(header.getByRole("button", { name: "立即核对" })).toHaveCount(0);
  } else {
    for (const label of ["重新执行订阅", "立即核对", "强制预热资源"]) {
      await expect(header.getByRole("button", { name: label })).toBeVisible();
    }
  }

  await header.getByRole("button", { name: "更多" }).click();
  await expect(page.getByRole("menuitem", { name: "归档" })).toBeVisible();
  if (narrow) await expect(page.getByRole("menuitem", { name: "立即核对" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("menu")).toHaveCount(0);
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
