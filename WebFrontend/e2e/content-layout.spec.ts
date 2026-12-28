import { expect, test, type Locator, type Page, type TestInfo } from "@playwright/test";
import { installMobileFixtures } from "./mobileFixtures";

async function bounds(locator: Locator) {
  await expect(locator).toBeVisible();
  return (await locator.boundingBox())!;
}

async function capture(page: Page, info: TestInfo, name: string) {
  const path = info.outputPath(name + ".png");
  await page.screenshot({ path, fullPage: false });
  await info.attach(name, { path, contentType: "image/png" });
}

async function themeColor(locator: Locator, token: string) {
  return locator.evaluate((el, token) => {
    const probe = document.createElement("span");
    probe.style.color = `var(${token})`;
    el.after(probe);
    try { return getComputedStyle(probe).color; }
    finally { probe.remove(); }
  }, token);
}

test("目录文字链接可辨，版本操作与文件信息分行、键盘依序可达", async ({ page }, info) => {
  await installMobileFixtures(page);
  const root = { id: "fixture", path: "/media", health: "healthy", inventoryState: "current",
    counts: { present: 1 }, quarantinedCount: 0, isFresh: true, schedule: { enabled: false, intervalSeconds: 900 } };
  await page.route("**/api/v1/assets/overview", route => route.fulfill({ json: {
    inventorySource: "filesystem", configuredPath: "/media", activeJobs: [], recentJobs: [], roots: [root],
  } }));
  await page.route("**/api/v1/assets/roots/fixture/scans?*", route => route.fulfill({ json: [] }));
  await page.route("**/api/v1/assets/roots/fixture/assets?*", route => route.fulfill({ json: { total: 1, items: [{
    id: "sample", state: "present", observation: { path: "/media/示例剧集/示例剧集.S01E02.strm",
      status: "verified", identity: { kind: "tv", season: 1, episode: 2, tmdbId: 1234 } },
  }] } }));
  await page.goto("/library/assets");
  const link = page.getByRole("link", { name: "管理扫描计划" });
  const media = page.getByRole("link", { name: "查看媒体", exact: true });
  const versions = page.getByRole("button", { name: "查看版本" });
  const summary = page.getByText("文件信息", { exact: true });
  const row = page.getByRole("article").filter({ has: versions });
  const [r, m, v, d] = await Promise.all([row, media, versions, summary].map(bounds));
  const [color, border, padding] = await row.evaluate(el => {
    const s = getComputedStyle(el);
    return [s.backgroundColor, s.borderRightWidth, s.paddingRight];
  });
  const linkColor = await link.evaluate(el => getComputedStyle(el).color);
  await info.attach("目录布局", { body: JSON.stringify({ r, m, v, d, linkColor, color }), contentType: "application/json" });
  await row.scrollIntoViewIfNeeded();
  await capture(page, info, "inventory");
  expect.soft(linkColor).toEqual(await themeColor(link, "--accent-fg"));
  await expect(link).toHaveCSS("text-decoration-line", "underline");
  await expect(media).toHaveCSS("text-decoration-line", "none");
  const nav = page.locator(page.viewportSize()!.width < 768 ? ".mobile-nav" : ".sidebar").getByRole("link", { name:"媒体库" });
  await expect(nav).toHaveCSS("text-decoration-line", "none");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  if (await page.evaluate(() => matchMedia("(hover: hover) and (pointer: fine)").matches)) {
    await link.hover();
    await expect(link).toHaveCSS("color", await themeColor(link, "--accent-fg-2"));
  }
  await link.focus();
  await expect(link).toHaveCSS("outline-style", "solid");
  const right = r.x + r.width - parseFloat(border) - parseFloat(padding);
  expect.soft(Math.abs(right - (v.x + v.width))).toBeLessThan(2);
  expect.soft(d.y).toBeGreaterThanOrEqual(Math.max(v.y + v.height, m.y + m.height));
  expect.soft(Math.abs(right - (d.x + d.width))).toBeLessThan(2);
  // Move with Tab, rather than programmatic click, to verify real key order.
  await media.focus(); await page.keyboard.press("Tab");
  await expect(versions).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(summary).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByText("文件编号 S01E02 · TMDB 1234")).toBeVisible();
  await page.keyboard.press("Enter");
  await expect(page.getByText("文件编号 S01E02 · TMDB 1234")).toBeHidden();
});

test("待办原因与洗版筛选在桌面收敛、手机占满可用宽度", async ({ page }, info) => {
  await installMobileFixtures(page);
  const desktop = page.viewportSize()!.width >= 768;
  await page.goto("/jobs/inbox");
  const reason = page.getByRole("combobox", { name: "按处理原因筛选" });
  const reasonBox = await bounds(reason);
  const reasonParent = await bounds(reason.locator(".."));
  await capture(page, info, "jobs");
  await page.route("**/api/v1/upgrade-assets", route => route.fulfill({ json: [{
    id: "sample", path: "电影/示例/在库.strm", ownership: "user", identity: { kind: "movie", tmdb_id: 13 },
  }] }));
  await page.goto("/library/upgrades");
  const views = page.getByRole("group", { name: "洗版视图" });
  await expect(views.getByRole("button",{name:"长期规则"})).toHaveAttribute("aria-pressed", "true");
  await views.getByRole("button",{name:"手动洗版"}).click();
  const title = page.getByRole("combobox", { name: "作品" });
  const [viewBox, titleBox, center] = await Promise.all([views, title, views.locator("..")].map(bounds));
  await capture(page, info, "upgrades");
  await info.attach("筛选宽度", { body: JSON.stringify({ reasonBox, reasonParent, center, viewBox, titleBox }), contentType: "application/json" });
  if (desktop) {
    for (const box of [reasonBox, titleBox]) {
      expect.soft(box.width).toBeGreaterThanOrEqual(280);
      expect.soft(box.width).toBeLessThanOrEqual(360);
    }
    expect.soft(viewBox.width).toBeLessThan(450);
  } else {
    expect.soft(Math.abs(reasonParent.width - reasonBox.width)).toBeLessThan(2);
    expect.soft(Math.abs(center.width - viewBox.width)).toBeLessThan(2);
    expect.soft(Math.abs(center.width - titleBox.width)).toBeLessThan(2);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  const manual = views.getByRole("button", { name:"手动洗版" });
  await manual.focus(); await page.keyboard.press("Shift+Tab");
  await expect(views.getByRole("button",{name:"执行记录"})).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  const rules = views.getByRole("button", { name:"长期规则" });
  await expect(rules).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(rules).toHaveAttribute("aria-pressed", "true");
});


test("缺集标题保留业务链接样式和可聚焦的跳转入口", async ({ page }) => {
  await installMobileFixtures(page);
  await page.route("**/api/v1/subscriptions/gaps?*", route => route.fulfill({ json: {
    total: 1, inventoryBlocked: 0, counts: { all: 1, waiting: 1, unavailable: 0, review: 0, processing: 0 },
    items: [{ subscriptionId: "sub-1", title: "将夜", season: 1, episode: 2,
      group: "waiting", searches: [], requiresDecision: false }],
  } }));
  await page.goto("/subscriptions/gaps");
  const link = page.getByRole("link", { name: "将夜 · S01E02" });
  await expect(link).toHaveCSS("color", await themeColor(link, "--accent-fg-2"));
  await expect(link).toHaveCSS("text-decoration-line", "underline");
  await link.focus();
  await expect(link).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/subscriptions\/sub-1\?.*episode=1x2/);
  await expect(page.getByRole("heading", { name: "将夜", exact: true, level: 1 })).toBeVisible();
});
