import { expect, test } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

for (const width of [320, 390, 430, 768, 1024, 1440]) {
  test(`${width}px 的核心页面与触控区域`, async ({ page }, testInfo) => {
    // Each viewport covers dozens of navigations and several full-page screenshots.
    test.setTimeout(150_000);
    const state = await installMobileFixtures(page);
    state.showcase = true;
    await page.route("**/api/v1/storage/resources?*",route=>route.fulfill({json:{items:[{
      id:"file-layout",path:"/library/共享目录/需要多看一眼的剧集名称.S02E39.2160p.mkv",
      state:"delivered",ownership:"system",references_count:1,
    }],total:1}}));
    await page.route("**/api/v1/upgrade-assets",route=>route.fulfill({json:[{
      id:"asset-layout",path:"剧集/布局测试剧/S01E04.strm",ownership:"system",
      identity:{kind:"tv",tmdb_id:42,season:1},
    }]}));
    await page.route("**/api/v1/external-sources", route => route.fulfill({ json: [] }));
    await page.route("**/api/v1/resources/res-1/episode-resolution", route => route.fulfill({ json: { items: [], seriesOptions: [] } }));
    await page.route("**/api/v1/reviews/inbox**", route => route.fulfill({ json: { items: [], total: 0, nextCursor: null } }));
    await page.route("**/api/v1/system/updates", route => route.fulfill({ json: {
      available: true, connected: true, automatic: false, suiteAutomatic: false, run: null,
      components: [{ id: "pansou", name: "PanSou", currentVersion: "v1.0.0", latestVersion: "v1.0.1", canUpdate: true, updateAvailable: true }],
    } }));
    await page.route("**/api/v1/transfers/batch-scope", route => route.fulfill({ json: {
      state: "completed", summary: { files: 1, subscriptionDelivered: 1 }, items: [],
    } }));
    await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
      total: 1, inventoryBlocked: 0, counts: { all: 1, waiting: 1, unavailable: 0, review: 0, processing: 0 },
      items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 3, group: "waiting",
        searches: [], requiresDecision: false, reason: "等待补搜可用资源" }],
    } }));
    await page.setViewportSize({ width, height: width >= 768 ? 900 : 844 });
    for (const [name, path] of [
      ["subscriptions", "/subscriptions"], ["archive", "/subscriptions?status=archived"], ["add", "/subscriptions/add"],
      ["confirm", "/subscriptions/tmdb/tv/271016?discover=1&q=九门"], ["manage", "/manage"], ["config", "/config?tab=network"],
      ["subscription", "/subscriptions/sub-1"], ["library", "/library"], ["resources", "/resources"],
      ["resource-storage", "/resources?view=files"], ["upgrade", "/library/upgrades?work=tv-42"],
      ["media-detail", "/library/media-1"], ["resource-detail", "/resources/res-1"], ["jobs", "/jobs"], ["job-detail", "/jobs/job:mobile-1"],
      ["logs", "/jobs?view=logs"], ["maintenance", "/maintenance"], ["updates", "/manage/updates"],
      ["assets", "/library/assets"], ["import", "/library/import"], ["import-history", "/library/import/history/history-1"],
      ["gaps", "/subscriptions/gaps"], ["transfers", "/resources/transfers"], ["batch", "/resources/transfers/batch-scope"],
      ["recycle", "/resources/recycle"], ["inbox", "/jobs/inbox"], ["queue", "/jobs/queue"], ["follow", "/jobs/follow"],
      ["decision", "/jobs/decisions/missing"], ["config-default", "/config"], ...["sources", "player", "pansou", "telegram", "channels", "bot", "paths", "resources", "retention"].map(tab => [`config-${tab}`, `/config?tab=${tab}`]),
    ]) {
      await page.goto(path);
      await expect(page.locator(".page-header h1")).toBeVisible();
      if(name==="resource-storage") await expect(page.getByText("需要多看一眼的剧集名称.S02E39.2160p.mkv",{exact:true})).toBeVisible();
      if(name==="upgrade") await expect(page.getByRole("button",{name:"预览洗版"})).toBeVisible();
      await expect(page.getByText("正在加载…", { exact: true }).first()).toBeHidden();
      await expect(page.locator("main")).not.toContainText("E2E fixture 未覆盖");
      const overflow = await page.evaluate(() => ({ width: innerWidth, scroll: document.documentElement.scrollWidth }));
      expect(overflow.scroll, `${name} ${width}px 页面横向溢出`).toBeLessThanOrEqual(overflow.width);
      if (width < 768) {
        const clipped = await page.locator(".module-section-nav a, .module-tabs button, .segmented-counts button").evaluateAll(nodes =>
          nodes.filter(node => {
            const box = node.getBoundingClientRect();
            return box.left < 0 || box.right > innerWidth || node.scrollWidth > node.clientWidth + 1;
          }).map(node => node.textContent));
        expect(clipped, name + " 导航与状态无需横滑").toEqual([]);
        const nav = page.getByRole("navigation", { name: "底部导航" });
        await expect(nav).toBeVisible();
        const links = nav.getByRole("link");
        const names = ["媒体库", "订阅", "资源", "任务", "系统"];
        await expect(links).toHaveCount(names.length);
        for (const [index, label] of names.entries()) {
          await expect(links.nth(index)).toHaveAccessibleName(label);
        }
        const tasks = nav.getByRole("link", { name: "任务", exact: true });
        await expect(tasks).toHaveAttribute("href", "/jobs");
        const badge = tasks.locator(".task-follow-count");
        await expect(badge).toHaveText("1");
        await expect(badge).toHaveAttribute("aria-hidden", "true");
        const announcement = page.locator("#job-follow-status");
        await expect(announcement).toHaveAttribute("aria-live", "polite");
        await expect(announcement).toHaveText(/本浏览器跟进 1 项任务/);
        await expect(tasks).toHaveAccessibleDescription(/本浏览器跟进 1 项任务/);
        const navBottom = await nav.evaluate(node => node.getBoundingClientRect().bottom);
        expect(navBottom).toBeLessThanOrEqual(await page.evaluate(() => window.innerHeight));
      }
      const controls = await page.locator("button:visible, main a:visible, main summary:visible, .mobile-nav a:visible").evaluateAll(nodes => nodes.map(node => {
        const { height, width } = node.getBoundingClientRect();
        return { label: node.getAttribute("aria-label") || node.textContent?.trim(), height, width };
      }));
      for (const { label, height, width } of controls) {
        expect(height, `${name}: ${label} 高度`).toBeGreaterThanOrEqual(44);
        expect(width, `${name}: ${label} 宽度`).toBeGreaterThanOrEqual(44);
      }
      const undersized = await page.locator('input:not([type="checkbox"]):not([type="radio"]), select, textarea').evaluateAll(fields => fields.filter(field => field.getClientRects().length && parseFloat(getComputedStyle(field).fontSize) < 16).length);
      expect(undersized, `${name} 输入框字号`).toBe(0);
      if (["library", "media-detail", "jobs", "job-detail", "subscriptions", "manage", "config", "subscription", "resource-storage", "upgrade"].includes(name)) {
        await page.screenshot({ path: testInfo.outputPath(`${width}-${name}.png`), fullPage: true });
      }
    }
    state.longTitles = true;
    await page.goto("/subscriptions/sub-1");
    await expect(page.getByRole("heading", { level: 1 })).toContainText("这是一部标题很长的剧集");
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.screenshot({ path: testInfo.outputPath(`${width}-long-title.png`), fullPage: true });
    await page.route("**/api/v1/auth/session", route => route.fulfill({ contentType: "application/json", body: JSON.stringify({ authenticated: false }) }));
    await page.goto("/dashboard");
    await expect(page.getByRole("heading", { name: "AutoMedia", exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
    await page.screenshot({ path: testInfo.outputPath(`${width}-login.png`), fullPage: true });
  });
}

test("媒体库加载、空白和错误状态", async ({ page }, testInfo) => {
  await installMobileFixtures(page);
  await page.setViewportSize({ width: 390, height: 844 });
  let finishLoading!: () => void;
  const loading = new Promise<void>(resolve => { finishLoading = resolve; });
  await page.route(/\/api\/v1\/library\?/, async route => {
    const keyword = new URL(route.request().url()).searchParams.get("query");
    if (keyword === "等待") await loading;
    return keyword === "出错"
      ? route.fulfill({ status: 503, json: { detail: "测试媒体库暂不可用" } })
      : route.fulfill({ json: { items: [], total: 0, nextCursor: null } });
  });
  try {
    await page.goto("/library?query=等待");
    await expect(page.getByText("正在加载…", { exact: true })).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath("390-library-loading.png") });
  } finally {
    finishLoading();
  }
  await expect(page.getByText("没有匹配的媒体")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("390-library-empty.png") });
  await page.goto("/library?query=出错");
  await expect(page.getByRole("alert")).toContainText("测试媒体库暂不可用");
  await page.screenshot({ path: testInfo.outputPath("390-library-error.png") });
});
